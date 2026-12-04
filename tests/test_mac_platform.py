"""macOS start-at-login, data folder and single instance. Pure parts run off macOS too."""
import os
import sys

import pytest

import mac_startup


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(mac_startup.Path, "home", classmethod(lambda cls: tmp_path))
    return tmp_path


def test_login_item_round_trip(home, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert mac_startup.enabled() is False
    mac_startup.set_enabled(True)
    assert mac_startup.enabled() is True
    assert (home / "Library" / "LaunchAgents" / "com.copythat.app.plist").exists()
    mac_startup.set_enabled(False)
    assert mac_startup.enabled() is False
    mac_startup.set_enabled(False)  # Already off: nothing to remove


def test_login_item_needs_the_installed_app(home, monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    with pytest.raises(ValueError):
        mac_startup.set_enabled(True)


def test_an_agent_for_another_copy_is_not_ours(home, monkeypatch):
    import plistlib
    path = home / "Library" / "LaunchAgents" / "com.copythat.app.plist"
    path.parent.mkdir(parents=True)
    path.write_bytes(plistlib.dumps({"Label": "com.copythat.app", "ProgramArguments": ["/elsewhere/CopyThat"]}))
    assert mac_startup.enabled() is False


def test_installed_mac_data_lives_in_application_support(monkeypatch, tmp_path):
    import app_paths
    monkeypatch.delenv("COPYTHAT_DATA_DIR", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(app_paths.Path, "home", classmethod(lambda cls: tmp_path))
    assert app_paths.data_directory() == tmp_path / "Library" / "Application Support" / "CopyThat"


@pytest.mark.skipif(os.name == "nt", reason="fcntl file lock: macOS and Linux")
def test_second_instance_is_refused(monkeypatch, tmp_path):
    monkeypatch.setenv("COPYTHAT_DATA_DIR", str(tmp_path))
    import mac_io
    with mac_io.single_instance() as first:
        # flock locks are per open file, so a second open in this process is refused too.
        with mac_io.single_instance() as second:
            assert first is True and second is False
    with mac_io.single_instance() as again:
        assert again is True


@pytest.mark.skipif(os.name == "nt", reason="mac_io imports fcntl")
def test_own_windows_never_receive_dictation(monkeypatch):
    import mac_io
    own = mac_io.Destination(os.getpid(), os.getpid(), "python")
    monkeypatch.setattr(mac_io, "foreground", lambda: own)
    assert mac_io.same_destination(own) is False
    other = mac_io.Destination(1, 1, "notes")
    monkeypatch.setattr(mac_io, "foreground", lambda: other)
    assert mac_io.same_destination(other) is True


@pytest.mark.skipif(os.name == "nt", reason="mac_io imports fcntl")
def test_only_normal_priority_is_honored():
    import mac_io
    assert mac_io.set_process_priority("normal") is True
    assert mac_io.set_process_priority("above_normal") is False
