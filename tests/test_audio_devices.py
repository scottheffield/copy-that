"""The device list is read again when a mic comes or goes, and never under an open stream."""
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from audio_devices import AudioDevices


@pytest.fixture
def port():
    """A stand-in for sounddevice that records each restart."""
    calls = []
    fake = SimpleNamespace(_terminate=lambda: calls.append("terminate"),
                           _initialize=lambda: calls.append("initialize"),
                           InputStream=lambda **options: Mock(), OutputStream=lambda **options: Mock())
    with patch.dict("sys.modules", sounddevice=fake):
        yield SimpleNamespace(calls=calls, sd=fake)


def wait_until(condition, seconds=3):
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        time.sleep(0.005)
    return condition()


def test_an_open_stream_holds_off_the_reading(port):
    devices = AudioDevices()
    stream = devices.open("InputStream", samplerate=16000)
    assert not devices.refresh(timeout=0.02) and port.calls == []
    devices.close(stream)
    devices.close(stream)  # A second close doesn't count twice
    assert devices.refresh(timeout=0) and port.calls == ["terminate", "initialize"]
    assert devices.generation == 1


def test_a_stream_that_will_not_open_or_close_does_not_hold_it_off(port):
    devices = AudioDevices()
    port.sd.InputStream = Mock(side_effect=OSError("gone"))
    with pytest.raises(OSError):
        devices.open("InputStream")
    stream = devices.open("OutputStream")
    stream.close.side_effect = OSError("unplugged")
    with pytest.raises(OSError):
        devices.close(stream)
    assert devices.refresh(timeout=0)


def test_opening_waits_for_a_reading_in_progress(port):
    devices, release, reading = AudioDevices(), threading.Event(), threading.Event()
    port.sd._terminate = lambda: (reading.set(), release.wait(3))
    refresh = threading.Thread(target=devices.refresh)
    refresh.start()
    assert reading.wait(3)
    opened = []
    opener = threading.Thread(target=lambda: opened.append(devices.open("InputStream")))
    opener.start()
    time.sleep(0.05)
    assert opened == []
    release.set()
    opener.join(3)
    refresh.join(3)
    assert len(opened) == 1


def test_a_failed_restart_is_tried_again_by_the_next_use(port):
    logged = []
    devices = AudioDevices(logged.append)
    works = port.sd._initialize
    port.sd._initialize = Mock(side_effect=OSError("busy"))
    assert not devices.refresh(timeout=0) and len(logged) == 1
    port.sd._initialize = works
    with devices.in_use():
        assert port.calls == ["terminate", "initialize"]


def test_a_burst_of_changes_is_one_reading_after_the_recording(port):
    devices, seen = AudioDevices(), []
    devices.SETTLE_SECONDS = 0.05
    devices._register = lambda: lambda: seen.append("unregistered")
    devices.watch(lambda: seen.append("changed"))
    stream = devices.open("InputStream")
    for _ in range(5):
        devices.changed()
        time.sleep(0.01)
    time.sleep(0.15)
    assert seen == [] and devices.stale
    devices.close(stream)
    assert wait_until(lambda: seen == ["changed"])
    assert port.calls == ["terminate", "initialize"] and not devices.stale
    devices.stop()
    assert seen == ["changed", "unregistered"]


def test_stopping_does_not_wait_for_a_recording(port):
    devices = AudioDevices()
    devices.SETTLE_SECONDS = 0.01
    devices._register = lambda: lambda: None
    devices.watch(Mock())
    devices.open("InputStream")
    devices.changed()
    time.sleep(0.05)
    devices.stop()
    assert not devices._thread.is_alive() and port.calls == []


def test_windows_can_deliver_each_kind_of_change():
    """Through the COM interface Windows calls, not the Python methods."""
    from audio_endpoints import IMMNotificationClient, PROPERTYKEY, _DeviceEvents
    changes = []
    client = _DeviceEvents(lambda: changes.append(1)).QueryInterface(IMMNotificationClient)
    client.OnDeviceStateChanged("{id}", 1)
    client.OnDeviceAdded("{id}")
    client.OnDeviceRemoved("{id}")
    assert len(changes) == 3
    client.OnDefaultDeviceChanged(0, 0, None)  # No id: the last device went away
    client.OnPropertyValueChanged("{id}", PROPERTYKEY())
    assert len(changes) == 3
