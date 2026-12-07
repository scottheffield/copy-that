"""The main window: one at a time, and its close button always closes it."""
import tkinter as tk

import customtkinter as ctk
import pytest

from dictation_engine import DEFAULT_CONFIG
from ui.meetings_page import MeetingsPage
from ui.settings import SettingsWindow


@pytest.fixture(scope="module")
def root():
    try:
        root = ctk.CTk()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    yield root
    root.destroy()
    del root
    import gc
    gc.collect()  # Free the interpreter on this thread, not a worker's (#88)


@pytest.fixture(autouse=True)
def no_real_meetings(monkeypatch, tmp_path):
    monkeypatch.setitem(DEFAULT_CONFIG, "meetings_dir", str(tmp_path / "no-meetings"))


def windows(root):
    return [w for w in root.winfo_children() if isinstance(w, tk.Toplevel) and w.winfo_exists()]


def close_button(root, win):
    """What clicking the title bar's X does."""
    root.tk.call(win.protocol("WM_DELETE_WINDOW"))


def test_open_meeting_while_the_window_is_being_built(root, monkeypatch, tmp_path):
    """The tray's Open shows a meeting 50 ms after asking for the window. Creating a
    CTkToplevel runs the event loop, so that timer could fire mid-build and build a
    second window; closing one then left the other unable to close."""
    window = SettingsWindow(root, dict(DEFAULT_CONFIG), [])
    folder = tmp_path / "meeting"
    real = ctk.CTkToplevel
    fired = []

    class TimerFiresMidBuild(real):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if not fired:
                fired.append(True)
                window.show_meeting(folder)

    shown = []
    monkeypatch.setattr(ctk, "CTkToplevel", TimerFiresMidBuild)
    monkeypatch.setattr(MeetingsPage, "show_detail", lambda page, f: shown.append(f))
    before = len(windows(root))
    window.show("Meetings")
    assert fired
    assert len(windows(root)) == before + 1
    assert window.page == "Meetings" and shown == [folder]
    close_button(root, window._win)
    assert not window.is_open
    assert len(windows(root)) == before


def test_close_button_closes_its_own_window(root):
    window = SettingsWindow(root, dict(DEFAULT_CONFIG), [])
    window.show()
    own = window._win
    other = tk.Toplevel(root)
    window._win = other  # As when a second window was built over it
    close_button(root, own)
    assert not own.winfo_exists()
    assert other.winfo_exists()
    other.destroy()
