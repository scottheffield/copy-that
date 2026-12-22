"""Theme changes must not interrupt a take or lose unsaved settings."""
import time
from unittest.mock import patch, MagicMock

import customtkinter as ctk
import pytest

from dictation_engine import DEFAULT_CONFIG, validate_config
from ui import theme
from ui.theme import ThemeController
from ui.settings import SettingsWindow
from ui.overlay import OverlayWindow


@pytest.fixture(scope="module")
def root():
    # A single Tcl interpreter avoids stale native CTk callbacks across roots.
    root = ctk.CTk()
    root.withdraw()
    yield root
    root.destroy()
    ctk.set_appearance_mode("system")


@pytest.fixture(autouse=True)
def no_real_meetings(monkeypatch, tmp_path):
    """Home and Meetings list meetings: keep every test off the user's own meetings folder."""
    monkeypatch.setitem(DEFAULT_CONFIG, "meetings_dir", str(tmp_path / "no-meetings"))


def test_follow_system_and_manual_override(root):
    changes = []
    with patch.object(ctk.AppearanceModeTracker, "detect_appearance_mode", return_value=0) as detect:
        controller = ThemeController(root, "system", changes.append)
        assert changes == ["light"]
        detect.return_value = 1
        ctk.AppearanceModeTracker.update()
        controller._refresh()
        assert changes == ["light", "dark"]
        controller.set_mode("light")
        ctk.AppearanceModeTracker.update()
        controller._refresh()
        assert changes == ["light", "dark", "light"]
        controller.set_mode("system")
        assert changes[-1] == "dark"
        controller.close()
        assert controller._timer is None


def test_settings_survive_appearance_change(root):
    saved = []
    settings = SettingsWindow(root, {**DEFAULT_CONFIG, "device": "CPU"}, [], saved.append)
    settings.show()
    settings._dictionary_box.insert("end", "\ncopy that = CopyThat")
    for mode in ("dark", "light"):
        ctk.set_appearance_mode(mode)
        settings.refresh_theme()
        assert settings._tab_rule.cget("bg") == theme.color(theme.BORDER, mode)
        for page in settings._pages:
            settings._select_page(page)
            root.update_idletasks()
            shown = settings._pages[page]
            assert getattr(shown, "_parent_frame", shown).pack_info()["fill"] == "both"
        settings._theme_var.set(mode.title())
        settings._apply()
        assert saved[-1]["theme"] == mode
        assert saved[-1]["device"] == "CPU"
        assert saved[-1]["dictionary"]["copy that"] == "CopyThat"
        validate_config(saved[-1])
    assert saved[-1]["meeting_speakers"] is True
    settings._speakers_var.set(False)
    settings._apply()
    assert saved[-1]["meeting_speakers"] is False
    assert saved[-1]["meeting_compress_audio"] is True
    settings._compress_var.set(False)
    settings._apply()
    assert saved[-1]["meeting_compress_audio"] is False
    settings._win.destroy()


def test_theme_keeps_active_pill_geometry_and_state(root):
    overlay = OverlayWindow(root)
    overlay.show_recording()
    overlay.set_field(True, (400, 200, 402, 220))
    overlay.set_recording_mode("locked")
    overlay.set_live_text("Let's move the review to Thursday.")
    root.update_idletasks()
    original = (overlay._win.geometry(), overlay._rec_start,
                overlay._bubble_text, overlay._rec_hint, overlay._state)
    for mode in ("light", "dark"):
        ctk.set_appearance_mode(mode)
        overlay.set_theme(mode)
        root.update_idletasks()
        assert (overlay._win.geometry(), overlay._rec_start,
                overlay._bubble_text, overlay._rec_hint, overlay._state) == original
    overlay.show_ready()
    overlay._win.destroy()


def test_history_both_themes_and_empty_state(root):
    for entries in ([], [{"text": "Sample transcript " * 80, "raw": "raw", "duration": 3}]):
        window = SettingsWindow(root, dict(DEFAULT_CONFIG), [], history=lambda e=entries: e)
        window.show("Dictation")
        for mode in ("light", "dark"):
            ctk.set_appearance_mode(mode)
            window.refresh_theme()
            root.update_idletasks()
            assert window.is_open and window.page == "Dictation"
        window._win.destroy()


def test_one_window_apply_only_on_settings_pages(root):
    pages, entries = [], [{"text": "First take", "raw": "first take", "duration": 1}]
    window = SettingsWindow(root, dict(DEFAULT_CONFIG), [], history=lambda: entries,
                            on_page_change=pages.append)
    window.show()
    root.update_idletasks()
    assert window._win.title() == "CopyThat"
    # On top only while it comes in front, then an ordinary window Alt-Tab can cover.
    assert window._win.attributes("-topmost")
    # Pump events instead of mainloop: a quit scheduled from after() sometimes never
    # returned from mainloop here, hanging the run (seen locally, not in CI).
    import time
    deadline = time.monotonic() + (window.FRONT_MS + 100) / 1000
    while time.monotonic() < deadline:
        root.update()
        time.sleep(0.01)
    assert not window._win.attributes("-topmost")
    assert window.page == "Home" and window._apply_btn.winfo_manager() == "" and window._cancel_btn.winfo_manager() == ""
    window.show("Dictation")
    root.update_idletasks()
    assert window.page == "Dictation" and window._apply_btn.winfo_manager() == "" and window._cancel_btn.winfo_manager() == ""
    labels = [w.cget("text") for w in window._pages["Dictation"].winfo_children()[-1].winfo_children()
              if isinstance(w, ctk.CTkLabel)]
    assert "First take" in labels
    entries.append({"text": "Second take", "raw": "second take", "duration": 1})
    window._select_page("General")
    window._select_page("Dictation")
    newest = window._pages["Dictation"].winfo_children()[3]
    assert "Second take" in [w.cget("text") for w in newest.winfo_children() if isinstance(w, ctk.CTkLabel)]
    window._select_page("Dictionary")
    assert window._apply_btn.winfo_manager() == ""  # Nothing to save yet
    assert pages == ["Home", "Dictation", "General", "Dictation", "Dictionary"]
    window._win.destroy()


def test_sidebar_runs_to_the_bottom_beside_the_button_bar(root):
    window = SettingsWindow(root, dict(DEFAULT_CONFIG), [])
    window.show("General")
    window._win.geometry("900x700")  # The saved size is applied later; fix one here
    root.update()
    sidebar, win = window._sidebar, window._win
    # The sidebar reaches the window's bottom edge; the button bar sits in the content column beside it.
    assert sidebar.winfo_rooty() + sidebar.winfo_height() == win.winfo_rooty() + win.winfo_height()
    assert window._status_label.winfo_rootx() >= sidebar.winfo_rootx() + sidebar.winfo_width()
    window._win.destroy()


def test_a_name_given_elsewhere_survives_apply(root):
    """Naming "Me" on a meeting while Settings is open: Apply must keep the new name,
    but an edit typed into Your name is the user's and wins."""
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meeting_my_name": "Al"}, [])
    window.show("General")
    window.config_changed("meeting_my_name", "Alex")
    assert window._name_var.get() == "Alex" and window._get_new_config()["meeting_my_name"] == "Alex"
    window._name_var.set("Typed")
    window.config_changed("meeting_my_name", "Sam")
    assert window._get_new_config()["meeting_my_name"] == "Typed"
    window.config_changed("meetings_dir", "D:/Meetings")
    assert window._get_new_config()["meetings_dir"] == "D:/Meetings"
    window._win.destroy()


def test_plain_open_lands_on_home_and_settings_keeps_its_tab(root):
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "main_window_page": "Meeting settings"}, [])
    window.show()
    assert window.page == "Home"
    window.show("Settings")
    assert window.page == "Meeting settings"  # The last tab, from before the window closed
    window._win.destroy()
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "main_window_page": "History"}, [])
    window.show("History")
    assert window.page == "Dictation"  # 0.3.x saved the old name
    window._win.destroy()


def test_theme_validation():
    assert DEFAULT_CONFIG["theme"] == "system"
    with pytest.raises(ValueError, match="theme"):
        validate_config({**DEFAULT_CONFIG, "theme": "automatic"})


def test_apply_theme_does_not_reload_engine():
    from app import GUIApp
    from dictation_engine import AppState
    app = GUIApp.__new__(GUIApp)
    app._config = dict(DEFAULT_CONFIG)
    app._engine = MagicMock(active=False, state=AppState.READY)
    app._overlay = MagicMock()
    app._tray = MagicMock()
    app._settings_win = None
    app._engine_started, app._offer_delete = True, []
    app._theme_controller = MagicMock()
    with patch("app.save_config") as save:
        app._on_settings_apply({**DEFAULT_CONFIG, "theme": "dark"})
        save.assert_called_once()
    app._engine.stop.assert_not_called()
    app._theme_controller.set_mode.assert_called_once_with("dark")


def test_highlight_validation():
    assert DEFAULT_CONFIG["highlight"] == "blue"
    for name in theme.HIGHLIGHTS:
        validate_config({**DEFAULT_CONFIG, "highlight": name})
    with pytest.raises(ValueError, match="highlight"):
        validate_config({**DEFAULT_CONFIG, "highlight": "yellow"})


def test_highlight_recolors_the_open_window_in_place(root):
    settings = SettingsWindow(root, dict(DEFAULT_CONFIG), [])
    settings.show("General")
    win = settings._win
    try:
        settings._pick_highlight("violet")
        assert settings._get_new_config()["highlight"] == "violet"
        assert settings._swatches["violet"].cget("border_color") == theme.TEXT
        theme.recolor(root, theme.set_highlight("violet"))
        settings.refresh_highlight()
        violet = theme.HIGHLIGHTS["violet"]
        assert settings._win is win  # Same window, recolored
        assert settings._apply_btn.cget("fg_color") == violet["ACCENT"]
        assert settings._nav_buttons["Settings"].cget("fg_color") == violet["SELECTED"]
        assert settings._swatches["blue"].cget("fg_color") == theme.HIGHLIGHTS["blue"]["ACCENT"]
        assert settings.page == "General"
        settings._paint_tabs()
        line = settings._tabs["General"][1]
        assert line.cget("bg") == theme.color(violet["ACCENT"])
    finally:
        theme.recolor(root, theme.set_highlight("blue"))
        win.destroy()
    assert theme.ACCENT == theme.HIGHLIGHTS["blue"]["ACCENT"]


def test_apply_highlight_does_not_reload_engine(root):
    from app import GUIApp
    from dictation_engine import AppState
    app = GUIApp.__new__(GUIApp)
    app._config = dict(DEFAULT_CONFIG)
    app._engine = MagicMock(active=False, state=AppState.READY)
    app._root, app._overlay, app._chip, app._tray = root, MagicMock(), MagicMock(), MagicMock()
    app._settings_win, app._welcome = None, None
    app._engine_started, app._offer_delete = True, []
    app._theme_controller = MagicMock()
    try:
        with patch("app.save_config"):
            app._on_settings_apply({**DEFAULT_CONFIG, "highlight": "teal"})
        assert theme.ACCENT == theme.HIGHLIGHTS["teal"]["ACCENT"]
        app._overlay.set_theme.assert_called_once()  # The bubble's waveform takes the new color
        app._engine.stop.assert_not_called()
    finally:
        theme.set_highlight("blue")


def test_scroll_page_shows_its_bar_only_when_it_overflows(root):
    from ui.controls import ScrollPage
    window = ctk.CTkToplevel(root)
    window.geometry("300x200")
    try:
        page = ScrollPage(window)
        page.pack(fill="both", expand=True)
        ctk.CTkLabel(page, text="One line").pack()
        window.update()
        assert not page._bar_shown and not page._scrollbar.grid_info()
        for n in range(30):
            ctk.CTkLabel(page, text=f"Line {n}").pack()
        window.update()
        assert page._bar_shown and page._scrollbar.grid_info()
    finally:
        window.destroy()


def test_scroll_page_bar_follows_the_page_without_flushing_layout(root):
    """The bar no longer forces Tk's layout on every redraw, but still tracks the scroll."""
    from ui.controls import ScrollPage
    window = ctk.CTkToplevel(root)
    window.geometry("300x200")
    try:
        page = ScrollPage(window)
        page.pack(fill="both", expand=True)
        for n in range(40):
            ctk.CTkLabel(page, text=f"Line {n}").pack()
        window.update()
        page._parent_canvas.yview_moveto(0.5)
        window.update()
        top, bottom = page._parent_canvas.yview()
        assert page._scrollbar.get() == (top, bottom) and 0.4 < top < 0.6
    finally:
        window.destroy()


def test_a_new_window_takes_its_monitors_scaling_before_it_is_built(root, monkeypatch):
    from customtkinter.windows.widgets.scaling.scaling_tracker import ScalingTracker
    from ui.screen import adopt_monitor_scaling
    window = ctk.CTkToplevel(root)
    try:
        start = ScalingTracker.window_dpi_scaling_dict[window]
        monkeypatch.setattr(ScalingTracker, "get_window_dpi_scaling", classmethod(lambda cls, w: start + 0.25))
        assert adopt_monitor_scaling(window)
        assert ScalingTracker.window_dpi_scaling_dict[window] == start + 0.25
        assert not adopt_monitor_scaling(window)  # Already right: nothing to do
    finally:
        window.destroy()


def test_dropdown_has_a_border_and_a_quiet_arrow(root):
    from ui.controls import Dropdown
    window = ctk.CTkToplevel(root)
    try:
        menu = Dropdown(window, values=["One", "Two"])
        menu.pack(fill="x")
        window.update_idletasks()
        arrow = lambda: menu._canvas.itemcget("dropdown_arrow", "fill")
        assert menu._box.cget("border_width") == 1
        assert menu.cget("button_color") == theme.FIELD  # No accent square
        assert arrow() == theme.color(theme.MUTED)
        menu._on_enter()
        assert arrow() == theme.color(theme.TEXT)
        assert menu._box.cget("border_color") == theme.MUTED
        menu._on_leave()
        assert arrow() == theme.color(theme.MUTED)
        menu.configure(state="disabled")
        menu._on_enter()
        assert not menu._hovering
        menu.pack_forget()
        assert not menu._box.winfo_manager()
    finally:
        window.destroy()


class FakeModels:
    """Model provider for card scenarios: parakeet and 4B installed, small downloading."""
    def __init__(self):
        self.calls = []
        self.states = {("speech", "parakeet"): ("installed", 1.0), ("cleanup", "4b"): ("removable", 1.0),
                       ("speech", "small"): ("downloading", 0.4)}

    def model_state(self, kind, key):
        return self.states.get((kind, key), ("available", 0.0))

    def download_model(self, kind, key):
        self.calls.append(("download", kind, key))

    def cancel_download(self, kind, key):
        self.calls.append(("cancel", kind, key))

    def remove_model(self, kind, key):
        self.calls.append(("remove", kind, key))


def test_model_cards_share_one_design_and_actions(root):
    models = FakeModels()
    saved = []
    settings = SettingsWindow(root, {**DEFAULT_CONFIG, "model_size": "parakeet", "device": "GPU"},
                              [], saved.append, models=models)
    settings.show()
    root.update_idletasks()
    cards = settings._cards
    assert cards[("speech", "parakeet")].state == "installed"
    assert cards[("speech", "small")].state == "downloading"
    assert cards[("speech", "base")].state == "available"
    assert cards[("cleanup", "4b")].state == "removable"
    assert cards[("cleanup", "8b")].state == "available"
    # A model that is not on disk cannot be selected.
    assert cards[("speech", "base")]._radio.cget("state") == "disabled"
    cards[("speech", "base")]._on_download()
    cards[("cleanup", "4b")]._on_remove()
    assert models.calls == [("download", "speech", "base"), ("remove", "cleanup", "4b")]
    settings._cleanup_var.set("4b")
    settings._on_cleanup_change()
    settings._apply()
    assert saved[-1]["cleanup_enabled"] is True and saved[-1]["cleanup_model_path"].endswith("Qwen3-4B-int4-ov")
    settings._cleanup_var.set("off")
    settings._apply()
    assert saved[-1]["cleanup_enabled"] is False
    settings._win.destroy()


def test_welcome_downloads_on_one_click(root):
    from ui.onboarding import WelcomeWindow
    models, started = FakeModels(), []
    models.states = {}
    welcome = WelcomeWindow(root, models, lambda: started.append(True))
    welcome.show()
    root.update_idletasks()
    assert [card.state for card in welcome._cards.values()] == ["queued", "queued", "queued"]
    welcome._primary_click()
    assert started == [True]
    models.states = {("speech", "parakeet"): ("installed", 1.0), ("cleanup", "4b"): ("downloading", 0.3)}
    welcome._poll()
    labels = lambda: (welcome._primary.cget("text"), welcome._secondary.cget("text"))
    assert labels() == ("Start dictating", "Stop downloads")
    # Polish is done; the meeting model still has to download, so it isn't "All set" yet.
    models.states = {("speech", "parakeet"): ("installed", 1.0), ("cleanup", "4b"): ("installed", 1.0)}
    welcome._poll()
    assert labels() == ("Start dictating", "Stop downloads")
    # Stopped: dictating closes the window, and the rest can still be downloaded.
    welcome._secondary_click()
    welcome._poll()
    assert labels() == ("Download the rest", "Start dictating") and welcome.is_open
    welcome._primary_click()
    welcome._poll()
    assert started == [True, True] and labels() == ("Start dictating", "Stop downloads")
    models.states[("speech", "turbo")] = ("installed", 1.0)
    welcome._poll()
    assert welcome._primary.cget("text") == "Start dictating"
    welcome._win.destroy()


def make_meeting(root_dir, name, started, title="Untitled", status="done", lines=()):
    import json
    folder = root_dir / name
    folder.mkdir(parents=True)
    (folder / "meta.json").write_text(json.dumps({"title": title, "started": started,
        "duration_seconds": 458.0, "status": status}), encoding="utf-8")
    (folder / "mic.wav").write_bytes(b"")
    if status == "done":
        body = "\n\n".join(f"**[00:{i:02d}] {who}:** {said}" for i, (who, said) in enumerate(lines))
        (folder / "transcript.md").write_text(f"# {title}\n\n{started[:16]} · 07:38\n\n{body}\n",
                                              encoding="utf-8")
    return folder


class FakeMeetings:
    def __init__(self):
        self.retranscribed = []

    def retranscribe_meeting(self, folder):
        self.retranscribed.append(folder)

    def meeting_in_use(self, folder):
        return False


def page_texts(widget):
    """Label texts, plus each tab-separated piece of each line of a text area (a transcript)."""
    import tkinter as tk
    out = []
    for child in widget.winfo_children():
        if isinstance(child, ctk.CTkLabel):
            out.append(child.cget("text"))
        elif isinstance(child, tk.Text):
            out.extend(piece for line in child.get("1.0", "end").splitlines() for piece in line.split("\t"))
        out.extend(page_texts(child))
    return out


class FakeRecorder(FakeMeetings):
    def __init__(self):
        super().__init__()
        self.state, self.resets = "idle", 0

    def meeting_status(self):
        return self.state, 75

    def toggle_meeting(self):
        self.state = "idle" if self.state == "recording" else "recording"

    def reset_stats(self):
        self.resets += 1


def test_home_shows_stats_streak_and_recent_meetings(root, tmp_path):
    from datetime import date, timedelta
    from usage_stats import UsageStats
    from ui import home_page
    meetings_dir = tmp_path / "meetings"
    for n, title in enumerate(("Kickoff", "Planning", "Check-in", "Oldest")):
        make_meeting(meetings_dir, f"2026-11-2{n} 0900", f"2026-11-2{4 - n}T09:00:00", title,
                     lines=[("Me", "Hello."), ("Paul Hepworth", "Hi."), ("Others", "Hey.")])
    stats = UsageStats(tmp_path / "stats.json")
    today = date.today()
    stats.record(" ".join(["word"] * 1200), 480, today=today - timedelta(days=1))
    stats.record("and a few more today", 2, today=today)
    provider = FakeRecorder()
    config = {**DEFAULT_CONFIG, "meetings_dir": str(meetings_dir), "meeting_my_name": "Sam"}
    window = SettingsWindow(root, config, [], meetings=provider, stats=stats)
    window.show()
    root.update_idletasks()
    texts = page_texts(window._pages["Home"])
    assert window.page == "Home"
    assert any(t.startswith("Good ") and t.endswith(", Sam") for t in texts)
    assert "1,205" in texts and "About 5 pages" in texts and "New milestone: you passed 1,000 words." in texts
    assert any(t.endswith("streak. Keep it going.") for t in texts)
    # The last three meetings, newest first; Sam first among the initials.
    titles = [t for t in texts if t in ("Kickoff", "Planning", "Check-in", "Oldest")]
    assert titles == ["Kickoff", "Planning", "Check-in"]
    assert home_page.meeting_people(meetings_dir / "2026-11-20 0900", "Sam")[:2] == [
        ("S", theme.ACCENT), ("P", __import__("ui.meetings_page", fromlist=["x"]).SPEAKER_COLORS[0])]
    assert window._home._canvas is not None and window._home._canvas.find_all()
    # Record meeting, then Stop with the time, from Home.
    record = window._home._record
    assert record.cget("text") == "Record meeting"
    record.invoke()
    assert record.cget("text").startswith("\u25a0  Stop") and __import__("meetings").clock(75) in record.cget("text")
    record.invoke()
    # A new take while Home is open redraws it.
    stats.record("one two three", 1, today=today)
    window.refresh_home()
    assert "1,208" in page_texts(window._pages["Home"])
    # With stats off, Home says how to turn them on and still lists meetings.
    window._config["usage_stats"] = False
    window.refresh_home()
    texts = page_texts(window._pages["Home"])
    assert any(t.startswith("Usage stats are off.") for t in texts) and "1,208" not in texts
    assert "Kickoff" in texts
    # Settings, General: the name, and Keep usage stats saves with Apply.
    window._select_page("General")
    window._name_var.set("  Me ")
    window._stats_var.set(False)
    new = window._get_new_config()
    assert new["meeting_my_name"] == "" and new["usage_stats"] is False
    window._name_var.set("Sam  Lee")
    assert window._get_new_config()["meeting_my_name"] == "Sam Lee"
    window._win.destroy()


def test_home_greeting_and_meeting_times():
    from datetime import datetime
    from ui.home_page import greeting, meeting_when
    assert greeting("Sam", datetime(2026, 11, 27, 9)) == "Good morning, Sam"
    assert greeting("", datetime(2026, 11, 27, 13)) == "Good afternoon"
    assert greeting("Sam", datetime(2026, 11, 27, 19)) == "Good evening, Sam"
    today = datetime(2026, 11, 27).date()
    item = {"started": datetime(2026, 11, 27, 9, 2), "duration": 42 * 60, "status": "done"}
    assert meeting_when(item, today) == "Today, 9:02 AM · 42 min"
    assert meeting_when({**item, "started": datetime(2026, 11, 26, 9)}, today) == "Yesterday · 42 min"
    assert meeting_when({**item, "started": datetime(2026, 11, 24, 9), "duration": 4818}, today) == "Tue · 1 hr 20 min"
    assert meeting_when({**item, "started": datetime(2025, 11, 3, 9), "duration": 3600}, today) == "Nov 3, 2025 · 1 hr"


def test_sidebar_settings_tabs_and_meetings_back_to_list(root, tmp_path):
    review = make_meeting(tmp_path, "2026-11-24 1300", "2026-11-24T13:00:00", "Design review",
                          lines=[("Me", "Let's start with onboarding.")])
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meetings_dir": str(tmp_path)}, [], meetings=FakeMeetings())
    window.show()
    root.update_idletasks()
    assert window.page == "Home"
    # Settings opens at General first, then at the last tab used.
    window._nav_buttons["Settings"].invoke()
    assert window.page == "General" and window._apply_btn.winfo_manager() == ""
    window._tabs["Meeting settings"][0].invoke()
    assert window.page == "Meeting settings"
    assert "Label speakers in meeting transcripts" in [
        w.cget("text") for w in all_widgets(window._pages["Meeting settings"]) if isinstance(w, ctk.CTkCheckBox)]
    assert window._tabs["Meeting settings"][1].cget("bg") == theme.color(theme.ACCENT)
    window._nav_buttons["Dictation"].invoke()
    window._nav_buttons["Settings"].invoke()
    assert window.page == "Meeting settings"
    window.show("Settings")  # The tray's Settings item
    assert window.page == "Meeting settings"
    # Meetings, clicked while a meeting is open, goes back to the list.
    window._nav_buttons["Meetings"].invoke()
    window._meetings_page.show_detail(review)
    assert "Let's start with onboarding." in page_texts(window._pages["Meetings"])
    window._nav_buttons["Meetings"].invoke()
    texts = page_texts(window._pages["Meetings"])
    assert "Design review" in texts and "Let's start with onboarding." not in texts
    # So does Meetings after leaving a meeting open for another page.
    window._meetings_page.show_detail(review)
    window._nav_buttons["Dictation"].invoke()
    window._nav_buttons["Meetings"].invoke()
    texts = page_texts(window._pages["Meetings"])
    assert window._meetings_page._detail is None and "Design review" in texts
    assert "Let's start with onboarding." not in texts
    window._win.destroy()


def test_meetings_page_lists_searches_and_renames(root, tmp_path):
    review = make_meeting(tmp_path, "2026-11-24 1300", "2026-11-24T13:00:00", "Design review",
                          lines=[("Me", "Let's start with onboarding."), ("Others", "The second screen feels crowded.")])
    make_meeting(tmp_path, "2026-11-21 0815", "2026-11-21T08:15:00", status="failed")
    provider = FakeMeetings()
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meetings_dir": str(tmp_path)}, [], meetings=provider)
    window.show("Meetings")
    root.update_idletasks()
    page = window._meetings_page
    texts = page_texts(window._pages["Meetings"])
    assert "Design review" in texts and "Untitled · 8:15 AM" in texts and "Transcription failed" in texts
    assert window._apply_btn.winfo_manager() == ""
    # Search reaches transcript text, not just titles.
    page._search.insert(0, "crowded")
    page._apply_search()
    texts = page_texts(page._results)
    assert "Design review" in texts and "Untitled · 8:15 AM" not in texts
    page._search.delete(0, "end")
    page._search.insert(0, "nothing like this")
    page._apply_search()
    assert any(t.startswith("No meetings match") for t in page_texts(page._results))
    # Detail view: preview, rename, re-transcribe.
    page.show_detail(review)
    texts = page_texts(window._pages["Meetings"])
    assert "Let's start with onboarding." in texts and "Others" in texts
    page._rename(review, "  Onboarding   review ", {"title": "Design review"})
    from meetings import read_meta, read_transcript
    assert read_meta(review)["title"] == "Onboarding review"
    assert read_transcript(review).startswith("# Onboarding review\n")
    page._retranscribe(review)
    assert provider.retranscribed == [review]
    # An untitled meeting shows an empty, outlined title field; typing then leaving saves it.
    untitled = tmp_path / "2026-11-21 0815"
    page.show_detail(untitled)
    assert page._title_field.get() == "" and page._title_field.cget("placeholder_text") == "Add a title"
    page._title_field.insert(0, "Standup")
    page._query = ""  # Clear the earlier search
    page.show_list()
    assert read_meta(untitled)["title"] == "Standup"
    # Rename from the list without opening the meeting.
    def widgets(parent, kind):
        found = []
        for child in parent.winfo_children():
            if isinstance(child, kind):
                found.append(child)
            found.extend(widgets(child, kind))
        return found
    renames = [b for b in widgets(page._results, ctk.CTkButton) if b.cget("text") == "Rename"]
    assert len(renames) == 2
    standup = next(b for b in renames if "Standup" in page_texts(b.master))
    standup.invoke()
    field = widgets(standup.master, ctk.CTkEntry)[0]
    assert field.get() == "Standup"
    field.delete(0, "end")
    field.insert(0, "Daily standup")
    page.save_pending()
    assert read_meta(untitled)["title"] == "Daily standup"
    page.show_list()
    for mode in ("dark", "light"):
        ctk.set_appearance_mode(mode)
        root.update_idletasks()
    window._win.destroy()


def test_retranscribing_meeting_shows_percent_and_explains_the_old_transcript(root, tmp_path):
    folder = make_meeting(tmp_path, "2026-11-25 1030", "2026-11-25T10:30:00", "Call",
                          lines=[("Me", "Hello there.")])
    from meetings import read_meta, write_meta
    meta = read_meta(folder)
    meta["status"] = "transcribing"
    write_meta(folder, meta)

    class Busy(FakeMeetings):
        def meeting_in_use(self, folder):
            return True

        def meeting_progress(self, folder):
            return "transcribing", 0.09

    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meetings_dir": str(tmp_path)}, [], meetings=Busy())
    window.show("Meetings")
    window._meetings_page.show_detail(folder)
    root.update_idletasks()
    texts = page_texts(window._pages["Meetings"])
    assert "9%" in texts and "Hello there." in texts
    assert any(t.startswith("Re-transcribing… The transcript below is the previous one") for t in texts)
    copy = [b for b in all_widgets(window._pages["Meetings"])
            if isinstance(b, ctk.CTkButton) and b.cget("text") == "Copy transcript path"]
    assert copy and copy[0].cget("state") == "disabled"
    assert copy[0].cget("fg_color") != theme.ACCENT  # Outlined while disabled, not washed-out blue
    window._meetings_page._stop_progress()
    window._win.destroy()


def test_retranscribe_shows_the_bar_before_a_percentage(root, tmp_path):
    folder = make_meeting(tmp_path, "2026-11-25 1030", "2026-11-25T10:30:00", "Call",
                          lines=[("Me", "Hello there.")])
    from meetings import read_meta, write_meta
    meta = read_meta(folder)
    meta["status"] = "transcribing"
    write_meta(folder, meta)

    class Waiting(FakeMeetings):
        def meeting_in_use(self, folder):
            return True

        def meeting_progress(self, folder):
            return "transcribing", None

    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meetings_dir": str(tmp_path)}, [], meetings=Waiting())
    window.show("Meetings")
    window._meetings_page.show_detail(folder)
    root.update_idletasks()
    texts = page_texts(window._pages["Meetings"])
    assert "Transcribing" in texts
    assert not any(t.endswith("%") for t in texts)
    assert any(t.startswith("Re-transcribing… The transcript below is the previous one") for t in texts)
    window._meetings_page._stop_progress()
    window._win.destroy()


def all_widgets(widget):
    for child in widget.winfo_children():
        yield child
        yield from all_widgets(child)


def test_meetings_page_empty_state(root, tmp_path):
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meetings_dir": str(tmp_path / "none")}, [])
    window.show("Meetings")
    assert any(t.startswith("No meetings yet") for t in page_texts(window._pages["Meetings"]))
    window._win.destroy()


def test_meetings_page_changes_the_folder_and_moves_meetings(root, tmp_path, monkeypatch):
    from tkinter import filedialog
    import ui.dialogs
    old, new = tmp_path / "old", tmp_path / "new"
    make_meeting(old, "2026-11-24 1300", "2026-11-24T13:00:00", "Design review")

    class Provider(FakeMeetings):
        busy = False
        calls = []

        def meetings_busy(self):
            return self.busy

        def set_meetings_dir(self, folder, move, on_done):
            self.calls.append((folder, move))
            window._config["meetings_dir"] = folder
            on_done(1 if move else 0, 0)

    provider = Provider()
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meetings_dir": str(old)}, [], meetings=provider)
    window.show("Meetings")
    page = window._meetings_page
    monkeypatch.setattr(filedialog, "askdirectory", lambda **kw: str(new))
    choices = []
    monkeypatch.setattr(ui.dialogs, "confirm", lambda *a, on_cancel=None: choices.append((a, on_cancel)))

    provider.busy = True
    page._change_root()
    assert not provider.calls and window._status_label.cget("text").startswith("Wait until")
    provider.busy = False
    page._change_root()
    (title, message), on_cancel = choices[-1][0][1:3], choices[-1][1]
    assert title == "Move your meetings?" and message.startswith("1 meeting saved in")
    choices[-1][0][5]()  # Move
    assert provider.calls == [(str(new), True)]
    assert page._meetings_dir() == str(new)
    window._win.destroy()


def test_meetings_header_records_and_holds_the_folder_menu(root, tmp_path, monkeypatch):
    make_meeting(tmp_path, "2026-11-24 1300", "2026-11-24T13:00:00", "Design review")

    class Provider(FakeMeetings):
        state, elapsed, toggles = "idle", 0, 0

        def meeting_status(self):
            return self.state, self.elapsed

        def toggle_meeting(self):
            self.toggles += 1
            self.state, self.elapsed = ("recording", 222) if self.state == "idle" else ("finishing", 0)

        def set_meetings_dir(self, folder, move, on_done):
            pass

    provider = Provider()
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meetings_dir": str(tmp_path)}, [], meetings=provider)
    window.show("Meetings")
    page = window._meetings_page
    # The header sits outside the scrolling body, so it stays put however long the list is.
    assert page._record.master.master is page._header
    assert "Meetings" in page_texts(page._header) and "Design review" not in page_texts(page._header)
    assert "Design review" in page_texts(page._page)
    assert page._record.cget("text").endswith("Record meeting")
    page._record.invoke()
    assert provider.toggles == 1 and page._record.cget("text").endswith("Stop  ·  03:42")
    page._record.invoke()
    assert page._record.cget("text") == "Finishing…" and page._record.cget("state") == "disabled"
    provider.state = "idle"
    page._update_record()
    assert page._record.cget("text").endswith("Record meeting")

    page._folder_menu()
    root.update_idletasks()
    texts = page_texts(page._menu)
    assert "Saved in" in texts and any(t.endswith(tmp_path.name) for t in texts)
    assert [item.cget("text") for item in page._menu_items] == ["Open meetings folder", "Change folder…"]
    page._close_menu()
    assert page._menu is None
    # The detail view drops the header; going back restores it.
    page.show_detail(tmp_path / "2026-11-24 1300")
    assert not page._header.winfo_ismapped() or not page._header.winfo_manager()
    page.show_list()
    assert page._header.winfo_manager() == "pack"
    window._win.destroy()


def test_long_meeting_folder_paths_are_shortened_in_the_middle(root):
    from ui.meetings_page import _shorten_path
    font = ctk.CTkFont(size=13)
    short = r"C:\Users\someone\CopyThat Meetings"
    assert _shorten_path(short, font, 10_000) == short
    long = r"C:\Users\someone\OneDrive - Company\Documents\Clients\Acme Corporation\2026\Meetings"
    fitted = _shorten_path(long, font, 300)
    assert fitted.split(chr(92))[:2] == ["C:", chr(0x2026)] and fitted.endswith(chr(92) + "Meetings")
    assert font.measure(fitted) <= 300
    assert font.measure(_shorten_path("x" * 400, font, 120)) <= 120


def test_unfinished_speakers_point_to_re_transcribe(root, tmp_path):
    folder = make_meeting(tmp_path, "2026-11-25 1030", "2026-11-25T10:30:00", "Call",
                          lines=[("Me", "Hello there.")])
    from meetings import read_meta, write_meta
    meta = read_meta(folder)
    meta["speakers"] = {"status": "interrupted"}
    write_meta(folder, meta)
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meetings_dir": str(tmp_path)}, [], meetings=FakeMeetings())
    window.show("Meetings")
    window._meetings_page.show_detail(folder)
    root.update_idletasks()
    texts = page_texts(window._pages["Meetings"])
    assert any(t.startswith("Finding speakers didn't finish") for t in texts)
    buttons = {b.cget("text"): b for b in all_widgets(window._pages["Meetings"]) if isinstance(b, ctk.CTkButton)}
    assert buttons["Re-transcribe"].cget("fg_color") == theme.ACCENT
    assert buttons["Copy transcript path"].cget("fg_color") != theme.ACCENT
    window._win.destroy()


def test_finding_speakers_shows_a_spinner_over_a_still_bar(root, tmp_path):
    folder = make_meeting(tmp_path, "2026-11-25 1030", "2026-11-25T10:30:00", "Call",
                          lines=[("Me", "Hello there.")])
    stage = ["speakers starting", 75.0]

    class Busy(FakeMeetings):
        def meeting_in_use(self, folder):
            return True

        def meeting_progress(self, folder):
            return tuple(stage)

    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meetings_dir": str(tmp_path)}, [], meetings=Busy())
    window.show("Meetings")
    page = window._meetings_page
    page.show_detail(folder)
    root.update_idletasks()
    _, label, _, bar = page._live[0]
    assert label.cget("text") == "Finding speakers \u00b7 step 1 of 2"
    assert bar.time_left.cget("text") == "01:15 so far"
    assert bar.spinner.widget.winfo_manager() == "pack" and bar.get() == 0 and bar.percent.cget("text") == ""
    stage[:] = ["speakers", 0.4]
    page._tick_progress()
    assert label.cget("text") == "Finding speakers \u00b7 step 2 of 2"
    assert bar.spinner.widget.winfo_manager() == "" and bar.percent.cget("text") == "40%"
    assert bar.time_left.cget("text") == ""  # Too soon to estimate
    texts = [w.cget("text") for w in all_widgets(page._header) if isinstance(w, ctk.CTkLabel)]
    assert not any("Finding speakers," in t for t in texts)  # The grey date line keeps out of it
    page._stop_progress()
    window._win.destroy()


def test_speaker_menu_adds_moves_and_renames(root, tmp_path):
    import meetings
    from audio_chunks import TimedWord
    folder = tmp_path / "2026-11-25 1030"
    folder.mkdir()
    meetings.write_meta(folder, {"title": "Call", "started": "2026-11-25T10:30:00",
                                 "duration_seconds": 60, "status": "done"})
    mic = [TimedWord("hi", 0.0), TimedWord("there", 0.4)]
    others = [TimedWord("hello", 5.0), TimedWord("yeah", 30.0)]
    meetings.write_words(folder, mic, others, True)
    meetings.rebuild_transcript(folder)

    class Names(FakeMeetings):
        my_name = None

        def set_meeting_my_name(self, name):
            self.my_name = name

    provider = Names()
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meetings_dir": str(tmp_path)}, [], meetings=provider)
    window.show("Meetings")
    page = window._meetings_page
    page.show_detail(folder)
    root.update()
    assert "Others \u25be" in page_texts(window._pages["Meetings"])
    # The menu opens on the release: opened on the press, it lost focus and closed at once.
    view = page._transcript
    others = view.speakers.index("Others \u25be")
    assert view.text.tag_bind(f"who{others}", "<ButtonRelease-1>", None)
    assert not view.text.tag_bind(f"who{others}", "<Button-1>", None)

    def menu_for(text):
        row = next(r for r in page._rows if r["text"] == text)
        page._speaker_menu(page._transcript.speaker_point(page._rows.index(row)), folder, row)
        root.update()
        entry = next(w for w in all_widgets(page._menu) if isinstance(w, ctk.CTkEntry))
        return entry

    # Type a new name: adds the speaker and moves just this line.
    entry = menu_for("yeah")
    entry.insert(0, "Alex")
    entry._entry.event_generate("<Return>")
    root.update()
    lines = meetings.transcript_lines(meetings.read_transcript(folder))
    assert [(s, t) for _, s, t in lines] == [("Me", "hi there"), ("Others", "hello"), ("Alex", "yeah")]
    # The pencil on the current speaker renames it on every line.
    entry = menu_for("hi there")
    pencil = next(w for w in all_widgets(page._menu) if isinstance(w, ctk.CTkButton) and w.cget("text") == "\u270e")
    pencil.invoke()
    root.update()
    assert entry.get() == "Me"
    entry.delete(0, "end")
    entry.insert(0, "Scott")
    entry._entry.event_generate("<Return>")
    root.update()
    lines = meetings.transcript_lines(meetings.read_transcript(folder))
    assert lines[0][1] == "Scott" and provider.my_name == "Scott"
    page._close_menu()
    window._win.destroy()


def test_renaming_a_meeting_moves_its_folder_and_the_page_follows(root, tmp_path):
    import meetings
    folder = make_meeting(tmp_path, "2026-11-24 1300", "2026-11-24T13:00:00", "Untitled",
                          lines=[("Me", "Hello there.")])
    holder = {}

    class Renames(FakeMeetings):
        def rename_meeting_folder(self, folder):
            new = meetings.retitle_folder(folder)
            holder["window"].meeting_moved(folder, new)
            return new

    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meetings_dir": str(tmp_path)}, [], meetings=Renames())
    holder["window"] = window
    window.show("Meetings")
    page = window._meetings_page
    page.show_detail(folder)
    root.update()
    page._rename(folder, "Design review", {"title": "Untitled"})
    root.update()
    new = tmp_path / "2026-11-24 1300 Design review"
    assert new.exists() and not folder.exists()
    assert page._detail == new and page._title_field.get() == "Design review"
    window._win.destroy()


def test_meeting_page_plays_from_a_clicked_line_and_saves_the_audio(root, tmp_path, monkeypatch):
    """#63: the player bar, click a line to play from it, the playing line lit, Save audio."""
    import numpy as np
    import sounddevice
    from tkinter import filedialog
    import meetings
    import playback
    folder = make_meeting(tmp_path, "2026-11-24 1300", "2026-11-24T13:00:00", "Design review",
                          lines=[("Me", "First line."), ("Others", "Second line."), ("Me", "Third line.")])
    t = np.arange(4 * meetings.RATE) / meetings.RATE
    for name in ("mic", "others"):
        (folder / f"{name}.wav").unlink(missing_ok=True)
        track = meetings.WavTrack(folder / f"{name}.wav")
        track.append((0.2 * np.sin(2 * np.pi * 300 * t)).astype(np.float32))
        track.close()

    class Stream:
        def __init__(self, **options):
            pass

        def start(self):
            pass

        def stop(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(sounddevice, "OutputStream", Stream)
    released = []

    class Provider(FakeMeetings):
        dictation = False

        def dictating(self):
            return self.dictation

        def playback_released(self):
            released.append(True)

    provider = Provider()
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meetings_dir": str(tmp_path)}, [], meetings=provider)
    window.show("Meetings")
    page = window._meetings_page
    page.show_detail(folder)
    root.update()
    texts = page_texts(window._pages["Meetings"])
    assert "00:00 / 00:04" in texts
    view = page._transcript
    assert len(view.starts) == 3
    # Clicking the second line's words plays from just before it, and lights it.
    assert view.text.tag_bind("say1", "<ButtonRelease-1>", None)
    page._play_from(view.starts[1][0])
    assert page._player.playing and playback.holding(folder)
    assert page._player.position == 0.7
    assert view.lit == 1 and "Second line." in view.lit_text()
    # Dictation pauses it, keeping the place; leaving the page also pauses.
    provider.dictation = True
    page._play_tick()
    root.update()  # The release reaches the app when idle
    assert not page._player.playing and not playback.holding(folder) and released
    provider.dictation = False
    page._toggle_play()
    window._select_page("General")
    assert not page._player.playing
    window._select_page("Meetings")
    # Save audio writes one MP3.
    target = tmp_path / "saved.mp3"
    monkeypatch.setattr(filedialog, "asksaveasfilename", lambda **_options: str(target))
    page._save_audio(folder, {"title": "Design review"})
    for _ in range(200):
        root.update()
        if page._export is None:
            break
        import time
        time.sleep(0.02)
    assert page._export is None and target.exists()
    window._close()
    assert page._player is None and not playback.holding(folder)


class FakePanelApp:
    """What the tray panel asks of the app (#90)."""
    def __init__(self):
        self.state, self.muted, self.calls = "idle", False, []

    def meeting_status(self):
        return self.state, 75

    def meeting_muted(self):
        return self.muted

    def dictation_status(self):
        return "Ready"

    def __getattr__(self, name):
        return lambda *args: self.calls.append((name, *args))


def test_tray_panel_records_renames_and_closes(root, tmp_path):
    from ui.tray_panel import TrayPanel
    from usage_stats import UsageStats
    make_meeting(tmp_path, "a", "2026-11-20T09:02:00", title="Budget review")
    make_meeting(tmp_path, "b", "2026-11-21T10:15:00")
    stats = UsageStats(tmp_path / "stats.json")
    stats.record("one two three", 2)
    app = FakePanelApp()
    panel = TrayPanel(root, app, stats, lambda: {"usage_stats": True}, lambda: str(tmp_path))
    panel.show(anchor=(800, 2000))
    root.update()
    texts = page_texts(panel._frame)
    assert "Ready" in texts and "3" in texts and "words" in texts and "Yesterday" not in texts
    assert panel._record.cget("text") == "Record meeting" and panel._mute.winfo_manager() == ""

    # Recording: Stop with the time, and Mute beside it.
    app.state = "recording"
    panel._update_meeting()
    assert panel._record.cget("text") == "■  Stop  ·  01:15" and panel._mute.cget("text") == "Mute mic"
    assert panel._mute.winfo_manager() == "pack"
    panel._toggle_mute()
    assert ("toggle_meeting_mute",) in app.calls

    # Titles edit in place: Enter saves, Escape puts the old one back, an empty field keeps it.
    def all_entries(widget):
        for child in widget.winfo_children():
            if isinstance(child, ctk.CTkEntry):
                yield child
            yield from all_entries(child)
    newest, budget = list(all_entries(panel._frame))
    assert newest.get() == "" and budget.get() == "Budget review"
    panel._start_edit(newest)
    panel.refresh()  # A refresh while editing must not throw the edit away
    assert newest.winfo_exists()
    newest.insert(0, "  Design   sync ")
    panel._finish(newest)
    assert ("rename_meeting", tmp_path / "b", "Design sync") in app.calls
    panel._start_edit(budget)
    budget.delete(0, "end")
    budget.insert(0, "Something else")
    panel._cancel(budget)
    assert budget.get() == "Budget review"
    panel._start_edit(budget)
    budget.delete(0, "end")
    panel._commit(budget)
    assert not [c for c in app.calls if c[0] == "rename_meeting" and c[1] == tmp_path / "a"]

    # A tray click closes it; the same click arriving after a focus-loss close doesn't reopen it.
    panel.toggle()
    assert not panel.is_open
    panel.toggle()
    assert not panel.is_open
    panel._closed_at = 0
    panel.toggle(anchor=(800, 2000))
    assert panel.is_open
    panel._then_close(app.open_main)
    assert not panel.is_open and ("open_main",) in app.calls


def _walk(widget):
    for child in widget.winfo_children():
        yield child
        yield from _walk(child)


def _assert_bottom_border_clear(card):
    """No child of a bordered card reaches its bottom border, where it would paint over it (#107)."""
    border = round(card.cget("border_width") * card._get_widget_scaling())
    inside = card.winfo_height() - border
    for child in card.winfo_children():
        if child is card._canvas or not child.winfo_ismapped():
            continue
        assert child.winfo_y() + child.winfo_height() <= inside, child


def settle(window, done, seconds=3.0):
    """Update window until done() is true or seconds pass."""
    deadline = time.monotonic() + seconds
    window.update()
    while not done() and time.monotonic() < deadline:
        time.sleep(0.02)
        window.update()


def test_flow_row_wraps_what_does_not_fit(root):
    from ui.controls import FlowRow
    window = ctk.CTkToplevel(root)
    window.geometry("300x200")
    try:
        row = FlowRow(window)
        row.pack(fill="x")
        buttons = [ctk.CTkButton(row, text=f"A longer button {n}", width=0) for n in range(6)]
        window.update()
        total = sum(b.winfo_reqwidth() for b in buttons)
        scale = window._get_window_scaling()
        window.geometry(f"{round(total / 2 / scale)}x200")  # Room for about half of them
        # A slow runner can need several passes for the resize, the row's <Configure> and
        # FlowRow's reflow (#121); wait until the buttons wrap, for up to 3 seconds.
        settle(window, lambda: len({b.winfo_y() for b in buttons}) > 1)
        lines = sorted({b.winfo_y() for b in buttons})
        assert len(lines) > 1 and lines[0] == 0
        assert all(b.winfo_x() + b.winfo_width() <= row.winfo_width() for b in buttons)
        assert row.winfo_height() >= max(b.winfo_y() + b.winfo_height() for b in buttons)
        window.geometry(f"{round(total * 1.5 / scale)}x200")
        settle(window, lambda: {b.winfo_y() for b in buttons} == {0})
        assert {b.winfo_y() for b in buttons} == {0}
    finally:
        window.destroy()


def test_meeting_actions_fit_the_default_window_width(root, tmp_path):
    from ui.controls import FlowRow
    folder = make_meeting(tmp_path, "2026-11-24 1300", "2026-11-24T13:00:00", "Design review",
                          lines=[("Me", "Hello."), ("Others", "Hi.")])
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meetings_dir": str(tmp_path)}, [], meetings=FakeMeetings())
    window.show("Meetings")
    window._meetings_page.show_detail(folder)
    window._win.geometry(f"{round(720 * window._win._get_window_scaling())}x700")  # The narrowest it goes
    root.update()
    row = next(w for w in _walk(window._pages["Meetings"]) if isinstance(w, FlowRow))
    buttons = [w for w in row.winfo_children() if w is not row._canvas]
    assert [b.cget("text") for b in buttons][-1] == "Delete"
    assert all(b.winfo_x() + b.winfo_width() <= row.winfo_width() for b in buttons)
    window._win.destroy()


def test_cards_keep_their_bottom_border_clear(root, tmp_path):
    from ui.tray_panel import TrayPanel
    from usage_stats import UsageStats
    for n in range(3):
        make_meeting(tmp_path, f"2026-11-2{n} 0900", f"2026-11-2{n}T09:00:00", f"Meeting {n}",
                     lines=[("Me", "Hello.")])
    stats = UsageStats(tmp_path / "stats.json")
    stats.record("one two three", 2)  # Dictated today: the card ends with the numbers
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meetings_dir": str(tmp_path)}, [],
                            meetings=FakeRecorder(), stats=stats)
    window.show()
    panel = TrayPanel(root, FakePanelApp(), stats, lambda: {"usage_stats": True}, lambda: str(tmp_path))
    panel.show(anchor=(800, 2000))
    root.update()
    try:
        cards = [w for frame in (window._pages["Home"], panel._frame) for w in _walk(frame)
                 if isinstance(w, ctk.CTkFrame) and w.cget("border_width") == 1]
        assert len(cards) >= 4  # Home's stat cards, heatmap and recent meetings; the tray's stats
        for card in cards:
            _assert_bottom_border_clear(card)
    finally:
        panel.close()
        window._win.destroy()


def test_start_with_windows_is_a_general_setting(root):
    state = {"on": False, "calls": []}

    def set_on(value):
        state["calls"].append(value)
        state["on"] = value

    applied = []
    window = SettingsWindow(root, dict(DEFAULT_CONFIG), [], applied.append,
                            startup=(lambda: state["on"], set_on))
    window.show("Settings")
    window._select_page("General")
    root.update_idletasks()
    texts = page_texts(window._pages["General"])
    assert "Startup" in texts and "It waits in the tray, ready to dictate." in texts
    assert window._startup_var.get() is False
    window._apply()
    assert state["calls"] == [] and len(applied) == 1  # Unchanged: Windows isn't touched
    window._startup_var.set(True)
    window._apply()
    assert state["calls"] == [True] and state["on"] and "startup" not in applied[-1]

    def refuse(value):
        raise OSError("denied")
    window._startup = (lambda: True, refuse)
    window._startup_var.set(False)
    window._apply()
    assert window._startup_var.get() is True and len(applied) == 2  # Put back, nothing applied
    window._win.destroy()

    # A dev build shows it greyed out.
    window = SettingsWindow(root, dict(DEFAULT_CONFIG), [], startup=(lambda: False, None))
    window.show("Settings")
    window._select_page("General")
    root.update_idletasks()
    assert "Only in the installed app." in page_texts(window._pages["General"])
    box = next(w for w in _walk(window._pages["General"]) if isinstance(w, ctk.CTkCheckBox)
               and w.cget("text") == "Start CopyThat when Windows starts")
    assert box.cget("state") == "disabled"
    window._win.destroy()


def test_import_picks_a_file_names_the_meeting_and_opens_it(root, tmp_path, monkeypatch):
    """Import… (#45): the file picker, then the dialog with the name filled in, then the
    new meeting open, reading its file."""
    import wave
    from datetime import datetime
    from tkinter import filedialog
    import meeting_import
    from meetings import read_meta
    from ui.meetings_page import progress_text, stage_text

    source = tmp_path / "phone" / "Voice 001.wav"
    source.parent.mkdir()
    with wave.open(str(source), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000), w.writeframes(bytes(32000))
    root_dir = tmp_path / "meetings"

    class Provider(FakeRecorder):
        imports = []

        def import_folder(self):
            return str(source.parent)

        def import_recording(self, path, title, started, duration=None):
            self.imports.append((path, title, started, duration))
            return meeting_import.create(root_dir, path, title, started, duration)

        def meeting_progress(self, folder):
            return "reading", 0.4

        def meeting_in_use(self, folder):
            return True

    asked = {}

    def pick(**options):
        asked.update(options)
        return str(source)

    monkeypatch.setattr(filedialog, "askopenfilename", pick)
    provider = Provider()
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meetings_dir": str(root_dir)}, [], meetings=provider)
    window.show("Meetings")
    page = window._meetings_page
    buttons = [b for b in all_widgets(page._header) if isinstance(b, ctk.CTkButton)]
    texts = [b.cget("text") for b in buttons]
    assert "Import…" in texts
    page._import()
    root.update()
    assert asked["initialdir"] == str(source.parent)
    assert ("Audio recordings", "*.m4a *.mp3 *.wav *.flac") in asked["filetypes"]
    dialog = next(w for w in root.winfo_children() if hasattr(w, "_import"))
    assert dialog._name.get() == "Voice 001"
    assert any(t.endswith("· 0:01") or t.endswith("· 00:01") for t in page_texts(dialog))
    dialog._name.delete(0, "end")
    dialog._name.insert(0, "Durable Panel Event")
    dialog._edit_when()
    dialog._when.delete(0, "end")
    dialog._when.insert(0, "Dec 1, 2026 10:06 AM")
    dialog._import()
    root.update_idletasks()
    (path, title, started, duration), = provider.imports
    assert (title, started, duration) == ("Durable Panel Event", datetime(2026, 12, 1, 10, 6), 1.0)
    folder = page._detail
    assert folder.name == "2026-12-01 1006 Durable Panel Event"
    assert read_meta(folder)["imported"]["name"] == "Voice 001.wav"
    texts = page_texts(window._pages["Meetings"])
    assert "Reading the recording" in texts and "40%" in texts
    assert progress_text(("reading", 0.4)) == "Reading the recording… 40%"
    assert stage_text(("reading", 0.4)) == "Reading the recording"
    page._stop_progress()
    window._win.destroy()


def test_import_dialog_wants_a_name_and_a_readable_time(root, tmp_path):
    from datetime import datetime
    from ui.import_dialog import import_dialog
    done = []
    dialog = import_dialog(root, tmp_path / "Voice 002.m4a",
                           {"started": datetime(2026, 12, 1, 9, 0), "duration": None},
                           lambda title, started: done.append((title, started)))
    root.update()
    dialog._name.delete(0, "end")
    dialog._import()
    assert not done and "Give the meeting a name." in page_texts(dialog)
    dialog._name.insert(0, "Standup")
    dialog._edit_when()
    dialog._when.delete(0, "end")
    dialog._when.insert(0, "sometime")
    dialog._import()
    assert not done and "Type the time like Dec 1, 2026 10:06 AM." in page_texts(dialog)
    dialog._when.delete(0, "end")
    dialog._when.insert(0, "12/2/2026 8:15 AM")
    dialog._import()
    assert done == [("Standup", datetime(2026, 12, 2, 8, 15))]


def test_a_redraw_queued_while_the_transcript_draws_leaves_one_transcript(root, tmp_path):
    """A redraw queued for idle time (a folder rename, say) runs inside the transcript's own
    update_idletasks: it must not leave a second transcript pane behind (#126 RC)."""
    import tkinter as tk
    folder = make_meeting(tmp_path, "2026-11-25 1030", "2026-11-25T10:30:00", "Call",
                          lines=[("Me", "Hello there.")])
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meetings_dir": str(tmp_path)}, [], meetings=FakeMeetings())
    window.show("Meetings")
    page = window._meetings_page
    page.show_detail(folder)
    root.update_idletasks()
    root.after_idle(page.render)
    page.render(keep_scroll=True)
    root.update()
    panes = [w for w in all_widgets(window._pages["Meetings"]) if isinstance(w, tk.Text)]
    assert len(panes) == 1
    window._win.destroy()


def _shown(window):
    return window._apply_btn.winfo_manager() == "pack" and window._cancel_btn.winfo_manager() == "pack"


def test_save_and_cancel_show_only_with_unsaved_changes(root):
    accept, saved = [False], []

    def on_apply(config):
        saved.append(config)
        return accept[0]
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "dictionary": {"acme": "ACME"}}, [], on_apply)
    window.show("General")
    root.update()
    assert not window.unsaved and not _shown(window)
    # Changing it and changing it back leaves nothing to save.
    window._beep_var.set(not window._beep_var.get())
    assert _shown(window)
    window._beep_var.set(not window._beep_var.get())
    assert not _shown(window)
    # The buttons stay off pages without settings, and are there on the way back.
    window._select_page("Dictionary")
    window._dictionary_box.insert("end", "\ncopy that = CopyThat")
    root.update()
    assert _shown(window)
    window._select_page("Home")
    assert window.unsaved and not _shown(window)
    window._select_page("Dictionary")
    assert _shown(window)
    # A refused save keeps the changes and the buttons; an accepted one clears them.
    window._apply()
    assert window.unsaved and _shown(window)
    accept[0] = None
    window._apply()
    assert saved[-1]["dictionary"]["copy that"] == "CopyThat"
    assert not window.unsaved and not _shown(window)
    window._win.destroy()


def test_cancel_puts_every_setting_back(root):
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "dictionary": {"acme": "ACME"}}, [])
    window.show("General")
    before, config = window._form(), window._get_new_config()
    for name, value in before.items():
        if isinstance(value, bool):
            getattr(window, name).set(not value)
    window._name_var.set("Typed")
    window._pick_highlight("violet")
    window._lang_var.set("French")
    window._on_language_change("French")
    window._cleanup_var.set("custom")
    window._on_cleanup_change()
    window._dictionary_box.insert("end", "\nnot an entry")
    root.update()
    assert _shown(window)
    window._cancel_btn.invoke()
    root.update()
    assert window._form() == before and window._get_new_config() == config
    assert window.is_open and not _shown(window)
    window._win.destroy()


def test_closing_with_unsaved_changes_asks_first(root, monkeypatch):
    import ui.dialogs
    asked, saved, closed = [], [], []

    class Dialog:
        def winfo_exists(self):
            return False

    def confirm(_root, title, message, yes, no, on_confirm, on_cancel=None):
        asked.append((yes, no, on_confirm, on_cancel))
        return Dialog()
    monkeypatch.setattr(ui.dialogs, "confirm", confirm)

    def opened(on_apply=saved.append):
        window = SettingsWindow(root, dict(DEFAULT_CONFIG), [], on_apply, on_close=lambda: closed.append(1))
        window.show("General")
        return window
    window = opened()
    window._close()
    assert asked == [] and closed == [1] and not window.is_open  # Nothing to lose
    window = opened()
    window._space_var.set(not window._space_var.get())
    window._select_page("Home")
    window._close()
    assert asked[-1][:2] == ("Save", "Discard") and window.is_open and closed == [1]
    asked[-1][2]()
    assert len(saved) == 1 and not window.is_open and closed == [1, 1]
    window = opened()
    window._space_var.set(not window._space_var.get())
    window._close()
    asked[-1][3]()
    assert len(saved) == 1 and not window.is_open
    # Quitting asks the same question, then goes on to quit instead of closing.
    window, quits = opened(), []
    window._space_var.set(not window._space_var.get())
    window.ask_to_save(then=lambda: quits.append(1))
    asked[-1][3]()
    assert quits == [1] and window.is_open
    window._discard()
    window._close()
    # A refused save keeps the window open, on a page with the buttons.
    window = opened(lambda _config: False)
    window._space_var.set(not window._space_var.get())
    window._select_page("Home")
    window._close()
    asked[-1][2]()
    assert window.is_open and window.page == "General" and _shown(window)
    window._win.destroy()


def _mic(index, name):
    return {"index": index, "name": name, "label": name, "key": f"Windows WASAPI:{name}"}


def test_the_mic_list_follows_what_is_connected(root):
    laptop, headset = _mic(4, "Laptop"), _mic(7, "Headset")
    saved = []
    config = {**DEFAULT_CONFIG, "input_device": 7, "input_device_key": headset["key"]}
    window = SettingsWindow(root, config, [laptop], saved.append)
    window.show("General")
    shown = lambda: window._mic_dropdown.cget("values")
    # The chosen mic is away: it stays chosen, also when another setting is saved.
    assert window._mic_var.get() == "Headset (not connected)" and "Laptop" in shown()
    window._beep_var.set(not window._beep_var.get())
    window._apply()
    assert (saved[-1]["input_device_key"], saved[-1]["input_device"]) == (headset["key"], 7)
    # It comes back under another number: same choice, nothing to save.
    window.set_input_devices([laptop, _mic(9, "Headset")])
    assert shown() == ["(default)", "Laptop", "Headset"]
    assert window._mic_var.get() == "Headset" and not window.unsaved
    assert window._get_new_config()["input_device"] == 7  # Not a reason to restart the engine
    # The popup lists what is connected when it opens.
    window._mic_dropdown._open_dropdown_menu()
    root.update()
    popup = next(w for w in window._mic_dropdown.winfo_children() if w.winfo_class() == "Toplevel")
    assert {w.cget("text") for w in all_widgets(popup) if isinstance(w, ctk.CTkButton)} == set(shown())
    window._mic_dropdown._open_dropdown_menu()  # A second click closes it
    # A new one can be chosen, and an unsaved choice survives the next change.
    window.set_input_devices([laptop, _mic(9, "Headset"), _mic(11, "Desk mic")])
    window._mic_var.set("Desk mic")
    window.set_input_devices([laptop])
    assert window._mic_var.get() == "Desk mic (not connected)" and window.unsaved
    assert "Headset (not connected)" in shown()
    window._discard()
    assert window._mic_var.get() == "Headset (not connected)" and not window.unsaved
    window._win.destroy()
    window.set_input_devices([laptop])  # Closed: kept for the next time it opens


def test_a_name_given_elsewhere_is_not_an_unsaved_change(root):
    window = SettingsWindow(root, {**DEFAULT_CONFIG, "meeting_my_name": "Al"}, [])
    window.show("General")
    window.config_changed("meeting_my_name", "Alex")
    assert not window.unsaved
    window._win.destroy()


def test_settings_can_quit_the_app(root):
    quits = []
    window = SettingsWindow(root, dict(DEFAULT_CONFIG), [], on_quit=lambda: quits.append(1))
    window.show("General")
    button = next(w for w in all_widgets(window._pages["General"])
                  if isinstance(w, ctk.CTkButton) and w.cget("text") == "Quit CopyThat")
    button.invoke()
    assert quits == [1]
    window._win.destroy()
