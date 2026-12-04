"""macOS counterpart of windows_io: the frontmost app, paste, modifiers, one instance.

Same functions and Destination shape as windows_io, so takes, the runtime and the
take log need no platform checks. Quartz and AppKit come from PyObjC and are
imported on first use; nothing is installed or posted on import.

macOS asks for two permissions, both under System Settings > Privacy & Security:
Accessibility (to post Cmd+V) and Input Monitoring (for the hotkey, see mac_hotkeys).
"""
import fcntl
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

# Marks events CopyThat posts, so the hotkey tap passes its own Cmd+V through.
INJECTED = 0x43545448  # "CTTH"

# Virtual key codes (Carbon kVK_*): layout-independent positions.
KEY_V, KEY_RETURN, KEY_COMMAND = 9, 36, 55


@dataclass(frozen=True)
class Destination:
    hwnd: int        # The app's process id: macOS gives no cheap window handle across apps
    pid: int
    process: str
    title: str = ""  # Window titles need Screen Recording permission; left empty


@contextmanager
def single_instance(name="CopyThatDictation"):
    """Keep one global-hotkey app per user: an exclusive lock on a file in the data folder."""
    from app_paths import data_directory
    folder = data_directory()
    folder.mkdir(parents=True, exist_ok=True)
    handle = open(folder / f"{name}.lock", "w")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError:
            acquired = False
        yield acquired
    finally:
        handle.close()  # Closing releases the lock.


def accessibility_trusted(prompt=False):
    """True when macOS lets this app post keystrokes. prompt=True opens the system dialog."""
    try:
        from ApplicationServices import AXIsProcessTrustedWithOptions, kAXTrustedCheckOptionPrompt
        return bool(AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: bool(prompt)}))
    except Exception:
        return False


def foreground():
    from AppKit import NSWorkspace
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    if app is None:
        return Destination(0, 0, "unknown")
    pid = int(app.processIdentifier())
    url = app.executableURL()
    process = (url.lastPathComponent() if url else app.localizedName() or "unknown").lower()
    return Destination(pid, pid, str(process), "")


def same_destination(destination):
    # Our own windows (pill, Settings, History) never receive dictation.
    if destination.pid == os.getpid():
        return False
    current = foreground()
    return bool(destination.hwnd) and current.pid == destination.pid


def _modifier_flags():
    import Quartz
    return Quartz.CGEventSourceFlagsState(Quartz.kCGEventSourceStateHIDSystemState)


def modifiers_down():
    import Quartz
    mask = (Quartz.kCGEventFlagMaskShift | Quartz.kCGEventFlagMaskControl
            | Quartz.kCGEventFlagMaskAlternate | Quartz.kCGEventFlagMaskCommand)
    return bool(_modifier_flags() & mask)


def send_keys(events, flags=0):
    """Post (key code, key-up) events to the system, marked as CopyThat's own."""
    import Quartz
    source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
    for code, up in events:
        event = Quartz.CGEventCreateKeyboardEvent(source, code, not up)
        Quartz.CGEventSetFlags(event, flags)
        Quartz.CGEventSetIntegerValueField(event, Quartz.kCGEventSourceUserData, INJECTED)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)


def set_process_priority(level):
    """Raising priority needs root on macOS; only "normal" can be honored."""
    return level == "normal"


_activity = None


def keep_full_speed(on=True):
    """Opt out of App Nap while there is work, the macOS form of Windows' EcoQoS.
    on=False hands the choice back to macOS."""
    global _activity
    try:
        from Foundation import NSProcessInfo
        info = NSProcessInfo.processInfo()
        if on and _activity is None:
            # NSActivityUserInitiatedAllowingIdleSystemSleep: no App Nap, but the
            # Mac may still sleep when idle.
            options = 0x00FFFFFF & ~(1 << 20)
            _activity = info.beginActivityWithOptions_reason_(options, "Transcribing")
        elif not on and _activity is not None:
            info.endActivity_(_activity)
            _activity = None
        return True
    except Exception:
        return False


def clipboard_sequence():
    from AppKit import NSPasteboard
    return int(NSPasteboard.generalPasteboard().changeCount())


_paste_lock = threading.Lock()


def paste_text(text, auto_enter=False, guard=lambda: True, commit=lambda: True):
    """Paste text and restore only the clipboard version owned by this paste.

    Same contract as windows_io.paste_text: the user's clipboard comes back after
    the target has read it, and the next paste waits for that restore.
    """
    if not text:
        return False
    import pyperclip
    import Quartz
    _paste_lock.acquire()
    copied = False
    try:
        if modifiers_down() or not guard():
            return False
        old = pyperclip.paste()
        pyperclip.copy(text)
        sequence = clipboard_sequence()
        copied = True
        time.sleep(0.05)
        if modifiers_down() or not guard():
            return False
        if not commit():
            return False
        command = Quartz.kCGEventFlagMaskCommand
        send_keys([(KEY_V, False), (KEY_V, True)], flags=command)
        if auto_enter:
            time.sleep(0.1)
            if not modifiers_down() and guard():
                send_keys([(KEY_RETURN, False), (KEY_RETURN, True)])
        return True
    finally:
        if copied:
            threading.Thread(target=_restore_clipboard, args=(pyperclip, old, text, sequence),
                             name="clipboard-restore").start()
        else:
            _paste_lock.release()


def _restore_clipboard(pyperclip, old, text, sequence):
    try:
        time.sleep(0.35)
        if clipboard_sequence() == sequence and pyperclip.paste() == text:
            pyperclip.copy(old)
    finally:
        _paste_lock.release()


def settle_clipboard(timeout=2):
    """Wait until no clipboard restore is pending."""
    if not _paste_lock.acquire(timeout=timeout):
        return False
    _paste_lock.release()
    return True
