"""macOS key events feed the same Gesture as Windows; these run on every platform."""
from mac_hotkeys import (FLAG_COMMAND, FLAG_CONTROL, FLAG_OPTION, FLAG_SHIFT, FLAGS_CHANGED, KEY_DOWN,
                         KEY_UP, OTHER_KEY, KeyboardHook, translate)
from hotkeys import ESCAPE, SPACE
import sys
import types

import pytest

CTRL_L, CMD_L, CMD_R, SHIFT_L, OPT_L, SPACE_KEY, ESC_KEY, Z_KEY, A_KEY = 59, 55, 54, 56, 58, 49, 53, 6, 0


def test_modifiers_are_pressed_and_released_by_their_flag():
    assert translate(FLAGS_CHANGED, CTRL_L, FLAG_CONTROL, set()) == (0xA2, True)
    assert translate(FLAGS_CHANGED, CTRL_L, 0, {0xA2}) == (0xA2, False)


def test_releasing_one_command_while_the_other_is_held():
    down = {0x5B, 0x5C}
    assert translate(FLAGS_CHANGED, CMD_R, FLAG_COMMAND, down) == (0x5C, False)


def test_keys_map_to_the_gesture_keys():
    assert translate(KEY_DOWN, SPACE_KEY, 0, set()) == (SPACE, True)
    assert translate(KEY_UP, ESC_KEY, 0, set()) == (ESCAPE, False)
    assert translate(KEY_DOWN, A_KEY, 0, set()) == (OTHER_KEY + A_KEY, True)


def test_other_flag_changes_are_ignored():
    assert translate(FLAGS_CHANGED, 57, 0x10000, set()) is None  # Caps Lock


@pytest.fixture(autouse=True)
def frontmost_app(monkeypatch):
    """mac_io needs macOS; the hook only asks it for the frontmost app."""
    monkeypatch.setitem(sys.modules, "mac_io", types.SimpleNamespace(foreground=lambda: "app"))


class Hook:
    def __init__(self, active=False):
        self.actions = []
        self.hook = KeyboardHook(lambda action, destination, epoch: self.actions.append(action),
                                 lambda: active)

    def flags(self, keycode, flags):
        return self.hook.handle(FLAGS_CHANGED, keycode, flags)

    def key(self, keycode, down=True):
        return self.hook.handle(KEY_DOWN if down else KEY_UP, keycode, 0)


def test_ctrl_cmd_hold_starts_and_release_stops():
    h = Hook()
    assert h.flags(CTRL_L, FLAG_CONTROL) is False
    assert h.flags(CMD_L, FLAG_CONTROL | FLAG_COMMAND) is True  # Swallowed: no Cmd shortcut fires
    assert h.actions == ["start"]
    assert h.key(A_KEY) is True  # Typing while held is swallowed
    h.flags(CMD_L, FLAG_CONTROL)
    assert h.actions == ["start", "stop"]


def test_space_locks_and_ctrl_cmd_again_stops():
    h = Hook()
    h.flags(CTRL_L, FLAG_CONTROL)
    h.flags(CMD_L, FLAG_CONTROL | FLAG_COMMAND)
    h.key(SPACE_KEY)
    h.key(SPACE_KEY, down=False)
    h.flags(CMD_L, FLAG_CONTROL)
    h.flags(CTRL_L, 0)
    assert h.actions == ["start", "lock"]
    h.flags(CTRL_L, FLAG_CONTROL)
    h.flags(CMD_L, FLAG_CONTROL | FLAG_COMMAND)
    assert h.actions == ["start", "lock", "stop"]


def test_escape_cancels_only_while_active():
    assert Hook(active=False).key(ESC_KEY) is False
    h = Hook(active=True)
    assert h.key(ESC_KEY) is True and h.actions == ["cancel"]


def test_shift_option_z_pastes_the_last_result():
    h = Hook()
    h.flags(SHIFT_L, FLAG_SHIFT)
    h.flags(OPT_L, FLAG_SHIFT | FLAG_OPTION)
    assert h.key(Z_KEY) is True
    assert h.actions == ["paste_last"]  # The Windows "mask" action is dropped


def test_finish_ends_a_take_from_another_thread():
    h = Hook()
    h.flags(CTRL_L, FLAG_CONTROL)
    h.flags(CMD_L, FLAG_CONTROL | FLAG_COMMAND)
    h.hook.finish(h.hook.gesture.epoch)
    h.key(A_KEY)  # Next event applies the finish
    assert h.hook.gesture.holding is False
