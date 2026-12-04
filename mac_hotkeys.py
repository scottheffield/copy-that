"""Ctrl+Cmd gestures on macOS through a Quartz event tap.

The gesture logic is hotkeys.Gesture, unchanged and already tested: macOS key codes
are translated to the Windows virtual keys it expects (Command stands in for Win,
Option for Alt), so hold-to-talk, Space to lock, Escape to cancel and the
paste-last shortcut behave the same on both platforms.

What differs from the Windows hook:
- macOS disables a tap whose callback is slow instead of removing it silently,
  and says so with an event; the tap is re-enabled and the runtime told.
- There is no Start menu to mask, so the "mask" action does nothing.
- A swallowed modifier never leaves a key "stuck" for other apps, so
  release_stuck has nothing to do.
- The tap needs Input Monitoring permission (and Accessibility to paste). Without
  it the hook waits, asks once, and starts by itself when permission is granted.
"""
import queue
import threading

from hotkeys import ALT, CTRL, ESCAPE, SHIFT, SPACE, WIN, Z, Gesture

# Carbon kVK_* key codes for the keys the gesture cares about, as Windows virtual keys.
KEYCODE_TO_VK = {
    59: 0xA2, 62: 0xA3,  # Control left, right
    55: 0x5B, 54: 0x5C,  # Command left, right (Win)
    56: 0xA0, 60: 0xA1,  # Shift left, right
    58: 0xA4, 61: 0xA5,  # Option left, right (Alt)
    49: SPACE, 53: ESCAPE, 6: Z,
}
VK_TO_KEYCODE = {vk: code for code, vk in KEYCODE_TO_VK.items()}
OTHER_KEY = 0x1000  # Other keys: above every Windows virtual key, so no collisions

# CGEventFlags for each modifier family.
FLAG_SHIFT, FLAG_CONTROL, FLAG_OPTION, FLAG_COMMAND = 0x20000, 0x40000, 0x80000, 0x100000
FAMILY_FLAG = {**{vk: FLAG_CONTROL for vk in CTRL}, **{vk: FLAG_COMMAND for vk in WIN},
               **{vk: FLAG_SHIFT for vk in SHIFT}, **{vk: FLAG_OPTION for vk in ALT}}

KEY_DOWN, KEY_UP, FLAGS_CHANGED = 10, 11, 12
TAP_DISABLED_BY_TIMEOUT, TAP_DISABLED_BY_USER = 0xFFFFFFFE, 0xFFFFFFFF

KEY_NAMES = {**{vk: "Ctrl" for vk in CTRL}, **{vk: "Cmd" for vk in WIN},
             **{vk: "Shift" for vk in SHIFT}, **{vk: "Option" for vk in ALT}}


def vk_for(keycode):
    return KEYCODE_TO_VK.get(keycode, OTHER_KEY + keycode)


def translate(event_type, keycode, flags, down):
    """(virtual key, pressed) for a tap event, or None to pass it on untouched.

    A modifier arrives as FLAGS_CHANGED with no up or down. It is pressed when its
    family's flag is set and it isn't already down; otherwise it was released (with
    both Commands held, releasing one leaves the flag set, hence the down check).
    """
    vk = vk_for(keycode)
    if event_type == KEY_DOWN:
        return vk, True
    if event_type == KEY_UP:
        return vk, False
    if event_type == FLAGS_CHANGED:
        family = FAMILY_FLAG.get(vk)
        if family is None:
            return None  # Caps Lock, Fn and the like: not part of any gesture
        return vk, bool(flags & family) and vk not in down
    return None


class KeyboardHook:
    PERMISSION_RETRY_SECONDS = 2.0

    def __init__(self, dispatch, active):
        self.dispatch, self.active = dispatch, active
        self.gesture = Gesture()
        self._commands = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._stopping = threading.Event()
        self._thread = None
        self._loop = None
        self._tap = None
        self._error = None

    def finish(self, epoch):
        self._commands.put(epoch)

    def release_stuck(self):
        return set()

    def start(self):
        """Install the tap. Without permission, ask once and keep trying in the background."""
        if self._try_start():
            return
        from mac_io import accessibility_trusted
        accessibility_trusted(prompt=True)
        self.dispatch("permission_needed", None, self.gesture.epoch)
        threading.Thread(target=self._wait_for_permission, name="keyboard-permission", daemon=True).start()

    def _wait_for_permission(self):
        while not self._stopping.wait(self.PERMISSION_RETRY_SECONDS):
            if self._try_start():
                self.dispatch("permission_granted", None, self.gesture.epoch)
                return

    def _try_start(self):
        self._ready.clear()
        self._error = None
        self._thread = threading.Thread(target=self._run, name="keyboard-tap", daemon=True)
        self._thread.start()
        if not self._ready.wait(5):
            return False
        return self._error is None

    def stop(self):
        self._stopping.set()
        try:
            import Quartz
            if self._tap is not None:
                Quartz.CGEventTapEnable(self._tap, False)
            if self._loop is not None:
                Quartz.CFRunLoopStop(self._loop)
        except Exception:
            pass
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(2)

    def _is_down(self, vk):
        import Quartz
        code = VK_TO_KEYCODE.get(vk)
        return code is not None and bool(
            Quartz.CGEventSourceKeyState(Quartz.kCGEventSourceStateHIDSystemState, code))

    def handle(self, event_type, keycode, flags):
        """Gesture decision for one event: True to swallow it. Separate from the tap for tests."""
        with self._lock:
            while not self._commands.empty():
                epoch = self._commands.get()
                if epoch == self.gesture.epoch:
                    self.gesture.finish()
            key = translate(event_type, keycode, flags, self.gesture.down)
            if key is None:
                return False
            vk, pressed = key
            swallow, actions = self.gesture.event(vk, pressed, self.active())
            for action in actions:
                if action == "mask":
                    continue  # No Start menu to keep closed
                destination = None
                if action == "start":
                    from mac_io import foreground
                    destination = foreground()
                self.dispatch(action, destination, self.gesture.epoch)
            return swallow

    def _run(self):
        try:
            import Quartz
            from mac_io import INJECTED

            def callback(proxy, event_type, event, refcon):
                try:
                    if event_type in (TAP_DISABLED_BY_TIMEOUT, TAP_DISABLED_BY_USER):
                        # macOS turned the tap off; a take in progress lost its stop.
                        Quartz.CGEventTapEnable(self._tap, True)
                        with self._lock:
                            epoch = self.gesture.epoch
                            self.gesture = Gesture()
                            self.gesture.epoch = epoch
                        self.dispatch("hook_reinstalled", None, epoch)
                        return event
                    if Quartz.CGEventGetIntegerValueField(event, Quartz.kCGEventSourceUserData) == INJECTED:
                        return event  # Our own Cmd+V and Return
                    keycode = Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode)
                    flags = Quartz.CGEventGetFlags(event)
                    return None if self.handle(event_type, keycode, flags) else event
                except Exception:
                    self.dispatch("hook_error", None, self.gesture.epoch)
                    return event

            mask = (Quartz.CGEventMaskBit(Quartz.kCGEventKeyDown) | Quartz.CGEventMaskBit(Quartz.kCGEventKeyUp)
                    | Quartz.CGEventMaskBit(Quartz.kCGEventFlagsChanged))
            tap = Quartz.CGEventTapCreate(Quartz.kCGSessionEventTap, Quartz.kCGHeadInsertEventTap,
                                          Quartz.kCGEventTapOptionDefault, mask, callback, None)
            if tap is None:
                raise PermissionError("Input Monitoring permission is needed for the hotkey")
            self._tap = tap
            self._callback = callback  # Keep the Python callable alive with the tap
            source = Quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
            self._loop = Quartz.CFRunLoopGetCurrent()
            Quartz.CFRunLoopAddSource(self._loop, source, Quartz.kCFRunLoopCommonModes)
            Quartz.CGEventTapEnable(tap, True)
            self._ready.set()
            Quartz.CFRunLoopRun()
        except Exception as error:
            self._error = error
            self._ready.set()
