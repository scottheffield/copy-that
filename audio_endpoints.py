"""Windows' current default speaker, asked of Windows itself each time.

PortAudio (and so PyAudioWPatch and sounddevice) reads the device list once
when it starts, so its idea of the default output never changes while the
app runs. Meeting recording follows the default speaker, so it asks the Core
Audio API instead. The caller's thread must have COM initialized.
"""
import ctypes
from ctypes import POINTER, Structure, c_float, c_int, c_ulong, c_ushort, c_void_p, c_wchar_p

from comtypes import COMMETHOD, COMObject, GUID, HRESULT, IUnknown, CoCreateInstance, CLSCTX_ALL

E_RENDER, E_CAPTURE = 0, 1  # Speakers, microphones
E_CONSOLE = 0                 # The role Windows' sound settings call the default
DEVICE_STATE_ACTIVE = 1
SESSION_ACTIVE = 1            # AudioSessionStateActive: a stream is open and running


class PROPERTYKEY(Structure):
    _fields_ = [("fmtid", GUID), ("pid", c_ulong)]


class PROPVARIANT(Structure):
    # Only the string case is read: vt == VT_LPWSTR (31), value is a wide string pointer.
    _fields_ = [("vt", c_ushort), ("r1", c_ushort), ("r2", c_ushort), ("r3", c_ushort),
                ("value", c_void_p), ("extra", c_void_p)]


PKEY_DEVICE_FRIENDLY_NAME = PROPERTYKEY(GUID("{A45C254E-DF1C-4EFD-8020-67D146A850E0}"), 14)
VT_LPWSTR = 31


class IPropertyStore(IUnknown):
    _iid_ = GUID("{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(c_ulong), "count")),
        COMMETHOD([], HRESULT, "GetAt", (["in"], c_ulong, "index"), (["out"], POINTER(PROPERTYKEY), "key")),
        COMMETHOD([], HRESULT, "GetValue", (["in"], POINTER(PROPERTYKEY), "key"),
                  (["out"], POINTER(PROPVARIANT), "value")),
    ]


class IMMDevice(IUnknown):
    _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
    _methods_ = [
        COMMETHOD([], HRESULT, "Activate", (["in"], POINTER(GUID), "iid"), (["in"], c_ulong, "context"),
                  (["in"], c_void_p, "params"), (["out"], POINTER(POINTER(IUnknown)), "interface")),
        COMMETHOD([], HRESULT, "OpenPropertyStore", (["in"], c_ulong, "access"),
                  (["out"], POINTER(POINTER(IPropertyStore)), "store")),
        COMMETHOD([], HRESULT, "GetId", (["out"], POINTER(c_wchar_p), "id")),
    ]


class IMMDeviceCollection(IUnknown):
    _iid_ = GUID("{0BD7A1BE-7A1A-44DB-8397-CC5392387B5E}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(c_ulong), "count")),
        COMMETHOD([], HRESULT, "Item", (["in"], c_ulong, "index"), (["out"], POINTER(POINTER(IMMDevice)), "device")),
    ]


class IMMNotificationClient(IUnknown):
    _iid_ = GUID("{7991EEC9-7E89-4D85-8390-6C703CEC60C0}")
    _methods_ = [
        COMMETHOD([], HRESULT, "OnDeviceStateChanged", (["in"], c_wchar_p, "id"), (["in"], c_ulong, "state")),
        COMMETHOD([], HRESULT, "OnDeviceAdded", (["in"], c_wchar_p, "id")),
        COMMETHOD([], HRESULT, "OnDeviceRemoved", (["in"], c_wchar_p, "id")),
        COMMETHOD([], HRESULT, "OnDefaultDeviceChanged", (["in"], c_ulong, "flow"), (["in"], c_ulong, "role"),
                  (["in"], c_wchar_p, "id")),
        COMMETHOD([], HRESULT, "OnPropertyValueChanged", (["in"], c_wchar_p, "id"), (["in"], PROPERTYKEY, "key")),
    ]


class IMMDeviceEnumerator(IUnknown):
    _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
    _methods_ = [
        COMMETHOD([], HRESULT, "EnumAudioEndpoints", (["in"], c_ulong, "flow"), (["in"], c_ulong, "mask"),
                  (["out"], POINTER(POINTER(IMMDeviceCollection)), "devices")),
        COMMETHOD([], HRESULT, "GetDefaultAudioEndpoint", (["in"], c_ulong, "flow"), (["in"], c_ulong, "role"),
                  (["out"], POINTER(POINTER(IMMDevice)), "device")),
        COMMETHOD([], HRESULT, "GetDevice", (["in"], c_wchar_p, "id"),
                  (["out"], POINTER(POINTER(IMMDevice)), "device")),
        COMMETHOD([], HRESULT, "RegisterEndpointNotificationCallback",
                  (["in"], POINTER(IMMNotificationClient), "client")),
        COMMETHOD([], HRESULT, "UnregisterEndpointNotificationCallback",
                  (["in"], POINTER(IMMNotificationClient), "client")),
    ]


class IAudioMeterInformation(IUnknown):
    _iid_ = GUID("{C02216F6-8C67-4B5B-9D00-D008E73E0064}")
    _methods_ = [COMMETHOD([], HRESULT, "GetPeakValue", (["out"], POINTER(c_float), "peak"))]


def _unused(name):
    # A vtable slot that is never called: declared only to keep later methods in place.
    return COMMETHOD([], HRESULT, name, (["in"], c_void_p, "unused"))


class IAudioSessionControl(IUnknown):
    _iid_ = GUID("{F4B1A599-7266-4319-A8CA-E70ACB11E8CD}")
    _methods_ = [COMMETHOD([], HRESULT, "GetState", (["out"], POINTER(c_int), "state"))] + [
        _unused(n) for n in ("GetDisplayName", "SetDisplayName", "GetIconPath", "SetIconPath",
                             "GetGroupingParam", "SetGroupingParam", "RegisterAudioSessionNotification",
                             "UnregisterAudioSessionNotification")]


class IAudioSessionControl2(IAudioSessionControl):
    _iid_ = GUID("{BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D}")
    _methods_ = [_unused("GetSessionIdentifier"), _unused("GetSessionInstanceIdentifier"),
                 COMMETHOD([], HRESULT, "GetProcessId", (["out"], POINTER(c_ulong), "pid"))]


class IAudioSessionEnumerator(IUnknown):
    _iid_ = GUID("{E2F5BB11-0570-40CA-ACDD-3AA01277DEE8}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(c_int), "count")),
        COMMETHOD([], HRESULT, "GetSession", (["in"], c_int, "index"),
                  (["out"], POINTER(POINTER(IAudioSessionControl)), "session")),
    ]


class IAudioSessionManager2(IUnknown):
    _iid_ = GUID("{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}")
    _methods_ = [_unused("GetAudioSessionControl"), _unused("GetSimpleAudioVolume"),
                 COMMETHOD([], HRESULT, "GetSessionEnumerator",
                           (["out"], POINTER(POINTER(IAudioSessionEnumerator)), "sessions"))]


CLSID_MM_DEVICE_ENUMERATOR = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")


def _friendly_name(device):
    store = device.OpenPropertyStore(0)  # STGM_READ
    value = store.GetValue(ctypes.byref(PKEY_DEVICE_FRIENDLY_NAME))
    try:
        if value.vt != VT_LPWSTR or not value.value:
            return None
        return ctypes.wstring_at(value.value)
    finally:
        ctypes.oledll.ole32.PropVariantClear(ctypes.byref(value))


class DefaultSpeaker:
    """Reads the default output's friendly name, e.g. "Speakers (EMEET OfficeCore M0 Plus)".
    Create and use it on one thread."""

    FLOW = E_RENDER

    def __init__(self):
        self._enumerator = CoCreateInstance(CLSID_MM_DEVICE_ENUMERATOR, IMMDeviceEnumerator, CLSCTX_ALL)

    def name(self):
        return _friendly_name(self._enumerator.GetDefaultAudioEndpoint(self.FLOW, E_CONSOLE))


class DefaultMicrophone(DefaultSpeaker):
    """The default input's friendly name, e.g. "Microphone (EMEET OfficeCore M0 Plus)"."""

    FLOW = E_CAPTURE


class _DeviceEvents(COMObject):
    """Passes on that a device was connected, disconnected, turned on or turned off."""

    _com_interfaces_ = [IMMNotificationClient]

    def __init__(self, on_change):
        super().__init__()
        self._on_change = on_change

    def OnDeviceStateChanged(self, this, id, state):
        self._on_change()
        return 0

    def OnDeviceAdded(self, this, id):
        self._on_change()
        return 0

    def OnDeviceRemoved(self, this, id):
        self._on_change()
        return 0

    # A new default needs no new list, and properties change all the time (volume, battery).
    def OnDefaultDeviceChanged(self, this, flow, role, id):
        return 0

    def OnPropertyValueChanged(self, this, id, key):
        return 0


def watch_endpoints(on_change):
    """Call on_change, on one of Windows' threads, whenever an audio device comes or goes.
    Returns a function that stops it. The caller's thread must be in the multithreaded apartment."""
    enumerator = CoCreateInstance(CLSID_MM_DEVICE_ENUMERATOR, IMMDeviceEnumerator, CLSCTX_ALL)
    events = _DeviceEvents(on_change)
    client = events.QueryInterface(IMMNotificationClient)
    enumerator.RegisterEndpointNotificationCallback(client)
    return lambda: enumerator.UnregisterEndpointNotificationCallback(client)


# Programs that carry calls. A browser counts: Google Meet plays from the browser,
# and the new Teams plays from its WebView2 process.
CALL_APPS = {"ms-teams.exe", "teams.exe", "msedgewebview2.exe", "zoom.exe", "slack.exe",
             "webex.exe", "ciscocollabhost.exe", "webexmta.exe", "discord.exe",
             "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "arc.exe", "vivaldi.exe"}


class SpeakerReading:
    """One speaker at one moment: its peak level (0-1) and whether a call program is playing on it."""

    def __init__(self, name, peak, call_app=False):
        self.name, self.peak, self.call_app = name, peak, call_app

    def __repr__(self):
        return f"SpeakerReading({self.name!r}, {self.peak:.3f}, call_app={self.call_app})"


_process_names = {}


def _process_name(pid):
    if pid in _process_names:
        return _process_names[pid]
    name = ""
    kernel = ctypes.windll.kernel32
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if handle:
        try:
            size = c_ulong(1024)
            buffer = ctypes.create_unicode_buffer(size.value)
            if kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                name = buffer.value.replace("/", "\\").rsplit("\\", 1)[-1].casefold()
        finally:
            kernel.CloseHandle(handle)
    if len(_process_names) > 500:
        _process_names.clear()
    _process_names[pid] = name
    return name


class ActiveSpeakers:
    """Every active output with its peak level and whether a call program plays on it.
    Reads Windows' own meters: no audio is opened. Create and use it on one thread."""

    def __init__(self):
        self._enumerator = CoCreateInstance(CLSID_MM_DEVICE_ENUMERATOR, IMMDeviceEnumerator, CLSCTX_ALL)

    def read(self):
        readings = []
        devices = self._enumerator.EnumAudioEndpoints(E_RENDER, DEVICE_STATE_ACTIVE)
        for index in range(devices.GetCount()):
            device = devices.Item(index)
            name = _friendly_name(device)
            if not name:
                continue
            meter = device.Activate(ctypes.byref(IAudioMeterInformation._iid_), CLSCTX_ALL, None)
            peak = meter.QueryInterface(IAudioMeterInformation).GetPeakValue()
            readings.append(SpeakerReading(name, float(peak), self._call_app(device)))
        return readings

    def _call_app(self, device):
        try:
            manager = device.Activate(ctypes.byref(IAudioSessionManager2._iid_), CLSCTX_ALL, None)
            sessions = manager.QueryInterface(IAudioSessionManager2).GetSessionEnumerator()
            for index in range(sessions.GetCount()):
                session = sessions.GetSession(index)
                if session.GetState() != SESSION_ACTIVE:
                    continue
                pid = session.QueryInterface(IAudioSessionControl2).GetProcessId()
                if pid and _process_name(pid) in CALL_APPS:
                    return True
        except Exception:
            pass
        return False


def product(name):
    """The hardware part of an endpoint name: "Speakers (6- Cirrus Logic XU)" -> "cirrus logic xu".
    A headset's mic and headphones share it; a laptop's array and speakers don't."""
    import re
    if not name:
        return ""
    inner = re.search(r"\((.*)\)\s*$", name)
    text = inner.group(1) if inner else name
    return re.sub(r"^\d+\s*-\s*", "", text).strip().casefold()


def same_device(mic, speaker):
    return bool(product(mic)) and product(mic) == product(speaker)
