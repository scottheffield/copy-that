"""Keeps the microphone and speaker list current while the app runs.

PortAudio (behind sounddevice) reads the device list once, when it starts, so a
headset connected later was missing until the app was restarted. Windows says when a
device comes or goes; the list is then read again by restarting PortAudio, which takes
0.1-0.3 s. That would cut off anything open, so it waits until no stream is, and every
sounddevice stream is opened and closed through here to know when that is.

Device numbers change with each reading: look one up and open it inside one in_use().
"""
import threading
from contextlib import contextmanager


class AudioDevices:
    SETTLE_SECONDS = 0.7  # One headset connecting is several changes in a row

    def __init__(self, log=lambda message: None):
        self.log = log
        self.generation = 0   # Goes up with each reading; device numbers are only good within one
        self.stale = False    # Windows reported a change that hasn't been read yet
        self._state = threading.Condition()
        self._users = 0
        self._streams = []
        self._reading = False
        self._down = False    # PortAudio didn't come back; the next user tries again
        self._changed = threading.Event()
        self._stopped = False
        self._thread = None
        self._on_change = None

    # -- Using devices -----------------------------------------------------

    def _acquire(self):
        with self._state:
            self._state.wait_for(lambda: not self._reading)
            if self._down:
                try:
                    import sounddevice as sd
                    sd._initialize()
                    self._down = False
                except Exception:
                    pass  # Opening a stream reports it
            self._users += 1

    def _release(self):
        with self._state:
            self._users -= 1
            self._state.notify_all()

    @contextmanager
    def in_use(self):
        """Holds the list still, so a device number looked up here is still right when opened."""
        self._acquire()
        try:
            yield
        finally:
            self._release()

    def open(self, kind, **options):
        """A sounddevice stream, kind "InputStream" or "OutputStream". Close it with close()."""
        self._acquire()
        try:
            import sounddevice as sd
            stream = getattr(sd, kind)(**options)
        except BaseException:
            self._release()
            raise
        with self._state:
            self._streams.append(stream)
        return stream

    def close(self, stream):
        """Close a stream from open(); closing it twice is fine."""
        try:
            stream.close()
        finally:
            with self._state:
                known = next((i for i, s in enumerate(self._streams) if s is stream), None)
                if known is not None:
                    del self._streams[known]
                    self._users -= 1
                    self._state.notify_all()

    # -- Reading the list again --------------------------------------------

    def refresh(self, timeout=None):
        """Read the device list again once nothing is using it. False if that took over timeout."""
        with self._state:
            if not self._state.wait_for(lambda: self._stopped or not (self._users or self._reading), timeout):
                return False
            if self._stopped:
                return False
            self._reading, self.stale = True, False
        try:
            import sounddevice as sd
            sd._terminate()
            self._down = True
            sd._initialize()
            self._down = False
        except Exception as error:
            self.log(f"Couldn't read the audio devices again ({type(error).__name__}: {error})")
            return False
        finally:
            with self._state:
                self.generation += 1
                self._reading = False
                self._state.notify_all()
        return True

    # -- Hearing about changes ---------------------------------------------

    def watch(self, on_change=lambda: None):
        """Read the list again when Windows reports a change, then call on_change (any thread)."""
        self._on_change = on_change
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="audio-devices", daemon=True)
            self._thread.start()

    def stop(self):
        with self._state:
            self._stopped = True
            self._state.notify_all()
        self._changed.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(1)

    def changed(self):
        """A device came or went. Runs on Windows' own thread, so it only takes a note."""
        self.stale = True
        self._changed.set()

    def _run(self):
        try:
            unregister = self._register()
        except Exception as error:
            self.log(f"Not watching for new audio devices ({type(error).__name__}: {error})")
            return
        try:
            while not self._stopped:
                self._changed.wait()
                while not self._stopped and self._changed.is_set():
                    self._changed.clear()
                    self._changed.wait(self.SETTLE_SECONDS)
                if not self._stopped and self.refresh():
                    self.log("Audio devices changed; read the list again")
                    try:
                        self._on_change()
                    except Exception as error:
                        self.log(f"Showing the new audio devices failed ({type(error).__name__})")
        finally:
            unregister()

    def _register(self):
        import sys
        sys.coinit_flags = 0  # Multithreaded: Windows calls back without needing a message loop here
        import comtypes
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        except OSError:
            pass  # Already initialized on this thread
        from audio_endpoints import watch_endpoints
        return watch_endpoints(self.changed)


devices = AudioDevices()
