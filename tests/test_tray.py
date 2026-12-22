import pystray

from ui.tray import TrayManager


def test_left_click_opens_settings_not_recording():
    opened = []
    tray = TrayManager(on_toggle=lambda: opened.append("toggle"), on_quit=lambda: None,
                       on_settings=lambda: opened.append("settings"))
    defaults = [item for item in tray._build_menu().items if item.default]
    assert [item.text for item in defaults] == ["Settings"]
    defaults[0](None)
    assert opened == ["settings"]


def test_left_click_opens_main_window_when_there_is_no_panel():
    opened = []
    tray = TrayManager(on_toggle=lambda: opened.append("toggle"), on_quit=lambda: None,
                       on_settings=lambda: opened.append("settings"),
                       on_history=lambda: opened.append("history"),
                       on_open=lambda: opened.append("open"))
    menu = tray._build_menu()
    defaults = [item for item in menu.items if item.default]
    assert [item.text for item in defaults] == ["Open CopyThat"]
    assert defaults[0].visible  # Shown bold at the top of the menu
    menu(None)  # What pystray runs on a left-click
    assert opened == ["open"]
    visible = [item.text for item in menu.items if item.visible]
    assert "Dictation history" in visible and "Settings" in visible


def test_mute_item_shows_only_during_a_meeting_and_is_checked_when_muted():
    state = {"recording": False, "muted": False}
    toggled = []
    tray = TrayManager(on_toggle=lambda: None, on_quit=lambda: None, on_meeting=lambda: None,
                       meeting_recording=lambda: state["recording"],
                       on_meeting_mute=lambda: toggled.append(True), meeting_muted=lambda: state["muted"])
    mute = next(item for item in tray._build_menu().items if item.text == "Mute my mic in the meeting")
    assert not mute.visible
    state["recording"] = True
    assert mute.visible and not mute.checked
    state["muted"] = True
    assert mute.checked
    mute(None)
    assert toggled == [True]


def test_left_click_opens_the_tray_panel_when_there_is_one():
    opened = []
    tray = TrayManager(on_toggle=lambda: opened.append("toggle"), on_quit=lambda: None,
                       on_open=lambda: opened.append("open"), on_panel=lambda: opened.append("panel"))
    menu = tray._build_menu()
    defaults = [item for item in menu.items if item.default]
    assert len(defaults) == 1 and not defaults[0].visible
    menu(None)  # What pystray runs on a left-click
    assert opened == ["panel"]
    # The menu still opens the main window, first, above a divider.
    first, divider, dictation = menu.items[:3]
    assert first.text == "Open CopyThat" and first.visible and not first.default
    assert divider is pystray.Menu.SEPARATOR and dictation.text == "Start dictation"
    first(None)
    assert opened == ["panel", "open"]


def test_menu_groups_dictation_meetings_and_settings():
    tray = TrayManager(on_toggle=lambda: None, on_quit=lambda: None, on_settings=lambda: None,
                       on_history=lambda: None, on_open=lambda: None, on_meeting=lambda: None,
                       on_meetings_folder=lambda: None, on_meeting_mute=lambda: None,
                       on_panel=lambda: None)
    shown = ["---" if item is pystray.Menu.SEPARATOR else item.text
             for item in tray._build_menu().items if item is pystray.Menu.SEPARATOR or item.visible]
    assert shown == ["Open CopyThat", "---", "Start dictation", "Dictation history", "---",
                     "Record meeting", "Open meetings folder", "---", "Settings", "---", "Quit CopyThat"]


def test_tooltip_has_a_line_per_part_and_fits_windows():
    from ui.tray import TOOLTIP_MAX, tooltip
    assert tooltip("0.4.1", "Ready") == "CopyThat 0.4.1\nDictation: Ready"
    assert tooltip("0.4.1", "Transcribing…", "Meeting: recording since 9:02 AM") == \
        "CopyThat 0.4.1\nDictation: Transcribing…\nMeeting: recording since 9:02 AM"
    long = tooltip("0.4.1", "Error: " + "x" * 60, "Meeting: recording since 10:02 AM, mic muted" + "y" * 40)
    assert len(long) == TOOLTIP_MAX and long.endswith("…")


def test_tooltip_follows_the_meeting():
    line = {"text": None}
    tray = TrayManager(on_toggle=lambda: None, on_quit=lambda: None, meeting_line=lambda: line["text"])
    tray.update_state("ready", "Ready")
    assert tray.tooltip().endswith("Dictation: Ready")
    line["text"] = "Meeting: recording since 9:02 AM"
    assert tray.tooltip().splitlines()[-1] == "Meeting: recording since 9:02 AM"


def test_quit_asks_only_while_a_meeting_records(monkeypatch):
    import app as app_module
    import ui.dialogs
    gui = app_module.GUIApp.__new__(app_module.GUIApp)
    gui._root, gui._quit_prompt, gui._settings_win = None, None, None
    quits, asked, recording = [], [], [False]
    gui._quit = lambda: quits.append(1)
    gui._meeting_recording = lambda: recording[0]
    monkeypatch.setattr(ui.dialogs, "confirm", lambda _root, _title, _message, yes, no, go: asked.append((yes, no, go)))
    gui._ask_to_quit()
    assert quits == [1] and asked == []
    recording[0] = True
    gui._ask_to_quit()
    assert quits == [1] and asked[0][:2] == ("Stop and quit", "Keep recording")
    asked[0][2]()
    assert quits == [1, 1]


def test_quit_asks_about_unsaved_settings_before_the_meeting():
    import app as app_module
    from types import SimpleNamespace
    gui = app_module.GUIApp.__new__(app_module.GUIApp)
    steps, nexts = [], []
    gui._settings_win = SimpleNamespace(unsaved=True, show=lambda: steps.append("show"),
                                        ask_to_save=lambda then: (steps.append("ask"), nexts.append(then)))
    gui._meeting_recording = lambda: False
    gui._quit = lambda: steps.append("quit")
    gui.quit_app()
    assert steps == ["show", "ask"]
    nexts[0]()
    assert steps == ["show", "ask", "quit"]


def test_closing_the_window_says_copythat_stays_on_for_three_days(monkeypatch):
    import app as app_module
    from datetime import date
    from types import SimpleNamespace
    gui = app_module.GUIApp.__new__(app_module.GUIApp)
    notes, today = [], [date(2026, 12, 1)]
    monkeypatch.setattr(app_module, "date", SimpleNamespace(today=lambda: today[0]))
    gui._config, gui._closing = {}, False
    gui._engine = SimpleNamespace(active=True, state=app_module.AppState.READY)
    gui._overlay = SimpleNamespace(show_notice=lambda text, label, seconds, by_tray: notes.append((text, by_tray)))
    gui._save_quietly = lambda: None
    gui._main_closed()
    assert notes == []  # The bubble belongs to the take; this close doesn't count
    gui._engine.active = False
    for day in (1, 2, 9, 10, 11):
        today[0] = date(2026, 12, day)
        for _ in range(4):
            gui._main_closed()  # Every close that day, not just the first
    assert len(notes) == 12 and "still on" in notes[0][0] and notes[0][1] is True
    assert gui._config["tray_note_days"] == ["2026-12-01", "2026-12-02", "2026-12-09"]
