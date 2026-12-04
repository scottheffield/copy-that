"""The desktop boundary: one import for everything that differs between Windows and macOS.

Callers import from here instead of windows_io or hotkeys. Each function resolves the
platform module when it is called, not when this module is imported, so a test that
patches windows_io.single_instance (say) still reaches every caller.

Windows keeps its existing modules unchanged: windows_io, hotkeys, focus_probe and
startup. macOS uses mac_io, mac_hotkeys, mac_focus and mac_startup.
"""
import importlib
import sys

MAC = sys.platform == "darwin"
WINDOWS = sys.platform == "win32"

# What the gesture is called in messages the user reads.
HOTKEY_NAME = "Ctrl+Cmd" if MAC else "Ctrl+Win"
PASTE_LAST_NAME = "Shift+Option+Z" if MAC else "Shift+Alt+Z"
OS_NAME = "macOS" if MAC else "Windows"

# Loaded by name below, so PyInstaller can't see them: packaging/CopyThat.spec bundles these.
WINDOWS_MODULES = ("windows_io", "hotkeys", "focus_probe", "startup")


def _module(windows, mac):
    return importlib.import_module(mac if MAC else windows)


def _io():
    return _module("windows_io", "mac_io")


def single_instance(*args, **kwargs):
    return _io().single_instance(*args, **kwargs)


def foreground():
    return _io().foreground()


def same_destination(destination):
    return _io().same_destination(destination)


def modifiers_down():
    return _io().modifiers_down()


def set_process_priority(level):
    return _io().set_process_priority(level)


def keep_full_speed(on=True):
    return _io().keep_full_speed(on)


def paste_text(text, auto_enter=False, guard=lambda: True, commit=lambda: True):
    return _io().paste_text(text, auto_enter, guard, commit)


def settle_clipboard(timeout=2):
    return _io().settle_clipboard(timeout)


def keyboard_hook(dispatch, active):
    """The global Ctrl+Win (Ctrl+Cmd on macOS) gesture listener; call start() on it."""
    return _module("hotkeys", "mac_hotkeys").KeyboardHook(dispatch, active)


def focus_probe(log):
    """Reports the focused text field and its caret, off the caller's thread."""
    return _module("focus_probe", "mac_focus").FocusProbe(log)


def startup():
    """The module with enabled() and set_enabled(value) for starting at sign-in."""
    return _module("startup", "mac_startup")
