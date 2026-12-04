"""macOS stand-in for focus_probe.FocusProbe.

Phase 1 reports "unknown" for every field, which the app already treats as "don't
warn, place the bubble by the pointer". Screen context for Polish is empty.

TODO (macOS contributor): use the Accessibility API (AXUIElementCreateSystemWide,
kAXFocusedUIElementAttribute, kAXSelectedTextRangeAttribute and
kAXBoundsForRangeParameterizedAttribute) to report editable and caret, and walk
the focused window's AXChildren for screen_terms, like focus_probe does with UI
Automation. Keep every call on one background thread, as focus_probe does.
"""
from focus_probe import FieldInfo


class FocusProbe:
    def __init__(self, log=lambda message: None):
        self._log = log

    def probe(self, hwnd, callback, retry_after=0.3):
        callback(FieldInfo(None))

    def read_screen(self, hwnd, callback, limit=3000):
        callback([], "", 0.0)

    def warm(self):
        pass
