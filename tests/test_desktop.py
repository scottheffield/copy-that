"""The desktop boundary picks the platform's module when called, not when imported."""
import re
import sys
import types
from pathlib import Path

import desktop


def test_windows_calls_reach_windows_io(monkeypatch):
    monkeypatch.setattr(desktop, "MAC", False)
    fake = types.SimpleNamespace(foreground=lambda: "win-window", modifiers_down=lambda: True,
                                 paste_text=lambda *a: ("pasted", a))
    monkeypatch.setitem(sys.modules, "windows_io", fake)
    assert desktop.foreground() == "win-window"
    assert desktop.modifiers_down() is True
    assert desktop.paste_text("hi", True)[0] == "pasted"


def test_mac_calls_reach_mac_io(monkeypatch):
    monkeypatch.setattr(desktop, "MAC", True)
    fake = types.SimpleNamespace(foreground=lambda: "mac-window", keep_full_speed=lambda on: on)
    monkeypatch.setitem(sys.modules, "mac_io", fake)
    assert desktop.foreground() == "mac-window"
    assert desktop.keep_full_speed(False) is False


def test_a_patch_made_after_import_still_applies(monkeypatch):
    """Tests patch windows_io.single_instance; callers import from desktop."""
    monkeypatch.setattr(desktop, "MAC", False)
    import windows_io
    monkeypatch.setattr(windows_io, "single_instance", lambda: "patched")
    assert desktop.single_instance() == "patched"


def test_hook_probe_and_startup_come_from_the_platform(monkeypatch):
    monkeypatch.setattr(desktop, "MAC", True)
    hook = types.SimpleNamespace(KeyboardHook=lambda dispatch, active: ("mac-hook", dispatch, active))
    probe = types.SimpleNamespace(FocusProbe=lambda log: ("mac-probe", log))
    start = types.SimpleNamespace(enabled=lambda: False)
    monkeypatch.setitem(sys.modules, "mac_hotkeys", hook)
    monkeypatch.setitem(sys.modules, "mac_focus", probe)
    monkeypatch.setitem(sys.modules, "mac_startup", start)
    assert desktop.keyboard_hook("d", "a") == ("mac-hook", "d", "a")
    assert desktop.focus_probe("log") == ("mac-probe", "log")
    assert desktop.startup() is start


def test_the_installer_bundles_every_windows_module():
    """desktop loads them by name, which PyInstaller can't follow; the spec lists them."""
    root = Path(__file__).resolve().parent.parent
    loaded = set(re.findall(r'_module\("(\w+)"', (root / "desktop.py").read_text()))
    assert loaded == set(desktop.WINDOWS_MODULES)
    spec = (root / "packaging" / "CopyThat.spec").read_text()
    assert "from desktop import WINDOWS_MODULES" in spec and "*WINDOWS_MODULES" in spec
