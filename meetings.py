"""Meeting mode: record the microphone and the laptop's audio output, then
transcribe both locally (#32).

A meeting is one folder under the meetings folder:

    2026-11-23 1630/
        mic.wav          what the microphone heard ("Me")
        others.wav       what the laptop played ("Others")
        transcript.md    timestamped, labeled transcript
        words.json       timed words per track, for labeling speakers later
        meta.json        title, start, duration, status

Both tracks are recorded as 16 kHz mono WAV, the rate the speech model uses.
The wave module rewrites the header on every write, so a crash leaves a
playable file. Once the transcript and speaker labels are done, each WAV is
compressed to mic.opus and others.opus, about a ninth of the size (#61).
Re-transcribe and speaker labeling read either.

Transcription runs in windows while the meeting is recorded, through the same
model as dictation. Dictation always goes first: meeting work only takes the
model while no dictation take is active, and abandons a window the moment one
starts.
"""
import json
import re
import threading
import time
import wave
from datetime import datetime
from pathlib import Path

import numpy as np

from audio_chunks import Cancelled, TimedWord, WindowedTranscript

RATE = 16000
STATUSES = ("recording", "transcribing", "done", "failed", "interrupted")
SILENCE_RMS = 0.003      # Below this, a 100 ms block counts as silent
DITHER_RMS = 0.0003      # Noise the model hears with meeting audio (about -70 dB); measured best of 1e-5 to 1e-3
HEARD_FRACTION = 0.01    # Others counts as heard when 1% of its blocks have sound
OTHERS_QUIET_SECONDS = 60  # Warn when you've talked but nothing came from the other side this long
UTTERANCE_GAP = 1.5      # Seconds of silence that end a transcript line
DICTATION_MARGIN = 0.3   # Seconds of mic left out before and after a dictation take
MUTE_MARKER_SECONDS = 5  # A manual mute at least this long is marked in the transcript


# -- Audio files --------------------------------------------------------------

class WavTrack:
    """A 16 kHz mono WAV that grows while recording and can be read meanwhile.

    len() and slicing return float32 samples, which is all WindowedTranscript
    needs, so an hour of audio never has to sit in memory.
    """

    HEADER = 44  # The wave module writes a plain 44-byte PCM header.

    def __init__(self, path, writable=True):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._writer = self._file = None
        if writable:
            self._file = open(self.path, "wb")
            self._writer = wave.open(self._file, "wb")
            self._writer.setnchannels(1)
            self._writer.setsampwidth(2)
            self._writer.setframerate(RATE)
            self._writer.writeframes(b"")
            self._file.flush()
            self.frames = 0
        else:
            self.frames = max(0, (self.path.stat().st_size - self.HEADER) // 2)
        # Unbuffered: a buffered reader could hand back bytes cached before the writer's latest block.
        self._reader = open(self.path, "rb", buffering=0)

    @classmethod
    def existing(cls, path):
        return cls(path, writable=False)

    def append(self, samples):
        if not len(samples):
            return
        pcm = np.clip(np.asarray(samples, dtype=np.float32) * 32767, -32768, 32767).astype("<i2")
        with self._lock:
            self._writer.writeframes(pcm.tobytes())
            self._file.flush()
            self.frames += len(pcm)

    def append_silence(self, count):
        self.append(np.zeros(int(count), dtype=np.float32))

    def __len__(self):
        return self.frames

    def __getitem__(self, key):
        if not isinstance(key, slice) or key.step not in (None, 1):
            raise TypeError("WavTrack supports contiguous slices only")
        start, stop, _ = key.indices(self.frames)
        if stop <= start:
            return np.zeros(0, dtype=np.float32)
        with self._lock:
            self._reader.seek(self.HEADER + start * 2)
            raw = self._reader.read((stop - start) * 2)
        return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768

    @property
    def seconds(self):
        return self.frames / RATE

    def close(self):
        with self._lock:
            if self._writer:
                self._writer.close()
                self._file.close()
                self._writer = self._file = None
            self._reader.close()


class ArrayTrack:
    """A finished track held in memory as 16-bit samples, read like a WavTrack.
    About 58 MB for an hour."""

    def __init__(self, pcm):
        self._pcm = np.asarray(pcm, dtype="<i2")
        self.frames = len(self._pcm)

    def __len__(self):
        return self.frames

    def __getitem__(self, key):
        if not isinstance(key, slice) or key.step not in (None, 1):
            raise TypeError("ArrayTrack supports contiguous slices only")
        return self._pcm[key].astype(np.float32) / 32768

    @property
    def seconds(self):
        return self.frames / RATE

    def close(self):
        pass


# -- Compressed audio (#61) ------------------------------------------------------
#
# Ogg Opus through libsndfile (the soundfile package). Its compression level maps
# to a bitrate: 0.0 is about 256 kbps and 1.0 about 6 kbps.

TRACKS = ("mic", "others")
OPUS_LEVEL = 0.832  # A 48 kbps target; speech with pauses comes out at 20-32 kbps, about 24 MB an hour for both tracks
COMPRESS_BLOCK = RATE * 60  # Samples encoded or checked at a time


def track_file(folder, name):
    """A track's audio file: the WAV while there is one, else the Opus; None when neither exists.
    A WAV beside an Opus means compression didn't finish, so the WAV is the one to trust."""
    folder = Path(folder)
    for suffix in (".wav", ".opus"):
        path = folder / f"{name}{suffix}"
        if path.exists():
            return path
    return None


def has_audio(folder):
    return any(track_file(folder, name) for name in TRACKS)


def read_opus(path):
    """An Opus track as 16-bit samples."""
    import soundfile
    with soundfile.SoundFile(str(path)) as f:
        if (f.samplerate, f.channels) != (RATE, 1):
            raise ValueError("Unexpected meeting audio format")
        return f.read(dtype="int16")


def open_track(path):
    """A finished track for reading, from its WAV or Opus file."""
    path = Path(path)
    if path.suffix.lower() == ".opus":
        return ArrayTrack(read_opus(path))
    return WavTrack.existing(path)


def compress_track(wav_path, report=lambda fraction: None, stopped=lambda: False):
    """Write name.opus beside name.wav, check it, then delete the WAV. True when done.

    Encoded to name.opus.part first and checked by decoding it all, so a crash or a
    bad file never costs the WAV. stopped() abandons the work and keeps the WAV."""
    import soundfile
    wav_path = Path(wav_path)
    final = wav_path.with_suffix(".opus")
    part = wav_path.with_name(final.name + ".part")
    source = WavTrack.existing(wav_path)
    try:
        total = len(source)
        with soundfile.SoundFile(str(part), "w", samplerate=RATE, channels=1, format="OGG",
                                 subtype="OPUS", compression_level=OPUS_LEVEL) as out:
            for start in range(0, total, COMPRESS_BLOCK):
                if stopped():
                    break
                out.write(source[start:start + COMPRESS_BLOCK])
                report(0.8 * min(total, start + COMPRESS_BLOCK) / max(1, total))
    finally:
        source.close()
    if stopped():
        part.unlink(missing_ok=True)
        return False
    decoded = 0
    with soundfile.SoundFile(str(part)) as check:
        while True:
            block = check.read(COMPRESS_BLOCK, dtype="int16")
            if not len(block):
                break
            decoded += len(block)
            report(0.8 + 0.2 * decoded / max(1, total))
    if decoded != total:
        part.unlink(missing_ok=True)
        raise ValueError(f"Compressed audio has {decoded} samples, expected {total}")
    part.replace(final)
    wav_path.unlink()
    return True


def compress_folder(folder, log=print, report=lambda fraction: None, stopped=lambda: False):
    """Compress a finished meeting's WAV tracks. Returns the bytes saved.
    A track that can't be compressed keeps its WAV; the next pass tries again."""
    folder = Path(folder)
    wavs = [folder / f"{name}.wav" for name in TRACKS if (folder / f"{name}.wav").exists()]
    saved = 0
    for i, wav in enumerate(wavs):
        if stopped():
            break
        before = wav.stat().st_size
        try:
            done = compress_track(wav, lambda f: report((i + f) / len(wavs)), stopped)
        except Exception as error:  # A file open elsewhere, a full disk, a codec error
            log(f"Meeting: could not compress {wav.name} in {folder.name} ({type(error).__name__})")
            continue
        if done:
            saved += before - wav.with_suffix(".opus").stat().st_size
    return saved


def compressible(root, skip=lambda folder: False):
    """Finished meetings that still have a WAV: transcript done, speaker labels no longer
    pending, running, or interrupted. skip(folder) leaves a folder in use alone."""
    root = Path(root)
    found = []
    if not root.is_dir():
        return found
    for meta_path in sorted(root.glob("*/meta.json")):
        folder = meta_path.parent
        if skip(folder) or not any((folder / f"{name}.wav").exists() for name in TRACKS):
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        speakers = meta.get("speakers") if isinstance(meta.get("speakers"), dict) else {}
        if meta.get("status") == "done" and speakers.get("status") not in ("pending", "running", "interrupted"):
            found.append(folder)
    return found


def repair_wav(path):
    """Fix the header's lengths from the file size, for a file a crash left behind."""
    path = Path(path)
    size = path.stat().st_size
    if size < WavTrack.HEADER:
        return False
    data = (size - WavTrack.HEADER) // 2 * 2
    with open(path, "r+b") as f:
        f.seek(4)
        f.write((36 + data).to_bytes(4, "little"))
        f.seek(40)
        f.write(data.to_bytes(4, "little"))
    return True


class Resampler:
    """Streaming low-pass and linear-interpolation resampler to 16 kHz."""

    def __init__(self, rate_in, rate_out=RATE, taps=63):
        self.step = rate_in / rate_out
        self._pass = rate_in == rate_out
        cutoff = 0.45 * rate_out / rate_in  # Below the output's Nyquist, as a fraction of rate_in
        n = np.arange(taps) - (taps - 1) / 2
        h = 2 * cutoff * np.sinc(2 * cutoff * n) * np.hamming(taps)
        self._h = (h / h.sum()).astype(np.float32)
        self._history = np.zeros(taps - 1, dtype=np.float32)
        self._buffer = np.zeros(0, dtype=np.float32)
        self._pos = 0.0

    def __call__(self, samples):
        samples = np.asarray(samples, dtype=np.float32)
        if self._pass:
            return samples
        joined = np.concatenate([self._history, samples])
        filtered = np.convolve(joined, self._h, mode="valid").astype(np.float32)
        self._history = joined[-len(self._history):]
        self._buffer = np.concatenate([self._buffer, filtered])
        last = len(self._buffer) - 1
        if last < self._pos:
            return np.zeros(0, dtype=np.float32)
        count = int((last - self._pos) // self.step) + 1
        positions = self._pos + self.step * np.arange(count)
        out = np.interp(positions, np.arange(len(self._buffer)), self._buffer).astype(np.float32)
        following = self._pos + self.step * count
        used = min(int(following), len(self._buffer))  # The next position may lie past this block
        self._buffer = self._buffer[used:]
        self._pos = following - used
        return out


# -- Capture ------------------------------------------------------------------

class Level:
    """Latest block level and how many blocks had sound, for meters and labels."""

    def __init__(self):
        self.rms = 0.0
        self.blocks = 0
        self.heard = 0
        self.last_heard = None  # time.monotonic() of the last block with sound

    def add(self, samples):
        if not len(samples):
            return
        self.rms = float(np.sqrt(np.mean(np.square(samples))))
        self.blocks += 1
        if self.rms >= SILENCE_RMS:
            self.heard += 1
            self.last_heard = time.monotonic()

    @property
    def heard_fraction(self):
        return self.heard / self.blocks if self.blocks else 0.0


class Mutes:
    """When the meeting's mic is left out: manual mutes, and dictation takes with a margin.
    Times are time.monotonic(). Safe to call from the audio callback and the UI thread."""

    def __init__(self, dictating=lambda: False, margin=DICTATION_MARGIN):
        self._dictating, self.margin = dictating, margin
        self._lock = threading.Lock()
        self._manual = []     # [start, end or None]
        self._dictation = []  # [start, end or None]

    @property
    def manual(self):
        with self._lock:
            return bool(self._manual) and self._manual[-1][1] is None

    def set_manual(self, on, now=None):
        now = time.monotonic() if now is None else now
        with self._lock:
            open_span = bool(self._manual) and self._manual[-1][1] is None
            if on and not open_span:
                self._manual.append([now, None])
            elif not on and open_span:
                self._manual[-1][1] = now

    def sample(self, now):
        """Called per audio block with its capture start: note when dictation starts and stops."""
        try:
            dictating = bool(self._dictating())
        except Exception:
            dictating = False
        with self._lock:
            open_span = bool(self._dictation) and self._dictation[-1][1] is None
            if dictating and not open_span:
                self._dictation.append([now, None])
            elif not dictating and open_span:
                self._dictation[-1][1] = now

    def covers(self, start, end):
        """True when audio captured between start and end is left out."""
        inf = float("inf")
        with self._lock:
            for a, b in self._manual:
                if start < (inf if b is None else b) and end > a:
                    return True
            m = self.margin
            for a, b in self._dictation:
                if start < (inf if b is None else b + m) and end > a - m:
                    return True
        return False

    def manual_spans(self, origin, until):
        """Manual mutes as [start, end] seconds from origin; an open one ends at until."""
        with self._lock:
            return [[round(a - origin, 1), round((until if b is None else b) - origin, 1)]
                    for a, b in self._manual]


class MicCapture:
    """The microphone dictation uses, through sounddevice at 16 kHz.

    Audio is held back DICTATION_MARGIN seconds before it is written, so a
    dictation take also leaves out the moment just before it started.
    Left-out audio is written as silence, keeping the track in step with the clock.
    """

    SILENT_SECONDS = 5  # Exact zeros this long means the mic delivers nothing
    # Clock fill: the mic track came out 0.7-1.8 s short of the meeting, so the
    # Me lines drifted early. When the samples received fall behind the clock by
    # FILL_AFTER seconds on FILL_BLOCKS blocks in a row (not a burst catching up),
    # the missing time is written as silence where it went missing.
    FILL_AFTER = 0.25
    FILL_BLOCKS = 5
    REPORT_SECONDS = 60  # How often the log compares recorded audio with the clock

    def __init__(self, track, device=None, log=print, mutes=None):
        self.track, self.level, self._log = track, Level(), log
        self.mutes = mutes or Mutes()
        self._device = device
        self._last_sound = None
        self._blocks = []
        self._lock = threading.Lock()
        self._stream = None
        self._stop = threading.Event()
        self._writer = threading.Thread(target=self._drain, name="meeting-mic", daemon=True)
        self.name = None
        self._started = None
        self._flags = {}  # PortAudio status flags seen, e.g. input overflow, with counts
        self._t0 = None        # Capture start of the first block: the clock the track keeps
        self._received = 0     # Samples received plus silence filled, since _t0
        self._behind = 0       # Blocks in a row that arrived behind the clock
        self.filled = []       # (seconds into the track, seconds filled), for the log

    def start(self):
        import sounddevice as sd
        from audio_devices import devices
        from dictation_engine import _wasapi_convert, sound_mapper
        with devices.in_use():
            chosen = self._device() if callable(self._device) else self._device
            device = chosen if chosen is not None else sound_mapper("Input")
            self._stream = devices.open("InputStream", samplerate=RATE, channels=1, dtype="float32",
                                        blocksize=1600, callback=self._on_audio, device=device,
                                        extra_settings=_wasapi_convert(sd, device))
        try:
            self._stream.start()
        except Exception:
            stream, self._stream = self._stream, None
            devices.close(stream)
            raise
        self._started = time.monotonic()
        try:
            if chosen is not None:
                self.name = sd.query_devices(device)["name"]
            else:  # The sound mapper opened Windows' default; ask Windows which one that is.
                from audio_endpoints import DefaultMicrophone
                self.name = DefaultMicrophone().name()
        except Exception:
            self.name = None
        self.name = self.name or "Windows default microphone"
        self._log(f"Meeting: microphone {self.name}")
        self._last_sound = time.monotonic()
        self._writer.start()

    def _on_audio(self, indata, frames, time_info, status, now=None):
        now = time.monotonic() if now is None else now
        start = now - frames / RATE
        self.mutes.sample(start)
        with self._lock:
            if self._t0 is None:
                self._t0 = start
            block = (start, now, indata[:, 0].copy())
            gap = self._clock_gap(now, frames)
            if self._behind == 1:
                self._first_behind = (block, self._received)
            if gap:
                self._fill(gap, block)
            self._blocks.append(block)
            self._received += frames
            if status:
                key = str(status)
                self._flags[key] = self._flags.get(key, 0) + 1

    def _fill(self, gap, block):
        """Write gap samples of silence where the shortfall began: before the first block
        that arrived behind the clock, if it is still held back, else before this one."""
        first, at = getattr(self, "_first_behind", (None, self._received))
        index = next((i for i, held in enumerate(self._blocks) if held is first), None)
        if index is None:
            first, at, index = block, self._received, len(self._blocks)
        silence = (first[0] - gap / RATE, first[0], np.zeros(gap, dtype=np.float32))
        self._blocks.insert(index, silence)
        self._received += gap
        self.filled.append((round(at / RATE, 1), round(gap / RATE, 2)))

    def _clock_gap(self, now, frames):
        """Samples of silence to write before this block, when the mic has fallen behind the clock."""
        deficit = (now - self._t0) * RATE - (self._received + frames)
        if deficit < self.FILL_AFTER * RATE:
            self._behind = 0
            return 0
        self._behind += 1
        if self._behind < self.FILL_BLOCKS:
            return 0
        return int(deficit - 0.05 * RATE)  # Leave a little slack for delivery jitter

    @property
    def silent(self):
        """True when the mic has sent only exact zeros (or nothing) for SILENT_SECONDS.
        A quiet room still has noise; a muted or dead device sends zeros."""
        return self._last_sound is not None and time.monotonic() - self._last_sound > self.SILENT_SECONDS

    def _drain(self):
        next_report = time.monotonic() + self.REPORT_SECONDS
        while not self._stop.wait(0.1):
            self._flush()
            if time.monotonic() >= next_report:
                next_report += self.REPORT_SECONDS
                self._report()
        self._flush(final=True)
        self._report()

    def _report(self):
        """Diagnostic: the mic track has come out up to ~2 s shorter than the meeting.
        Log how far it is behind the clock, and any status flags, to find when that happens."""
        if self._started is None:
            return
        elapsed = time.monotonic() - self._started
        with self._lock:
            flags = dict(self._flags)
            held = sum(len(block) for _, _, block in self._blocks) / RATE
            filled = list(self.filled)
        recorded = self.track.seconds + held
        fill = sum(seconds for _, seconds in filled)
        self._log(f"Meeting: mic recorded {recorded:.1f}s of {elapsed:.1f}s "
                  f"(behind {elapsed - recorded:.2f}s)" + (f", flags {flags}" if flags else "")
                  + (f", filled {fill:.2f}s of gaps at {[at for at, _ in filled][-5:]}s" if filled else ""))

    def _flush(self, final=False, now=None):
        """Write blocks old enough that a dictation take starting now can't reach back over them."""
        cutoff = (time.monotonic() if now is None else now) - self.mutes.margin
        with self._lock:
            count = len(self._blocks) if final else sum(1 for b in self._blocks if b[1] <= cutoff)
            ready, self._blocks = self._blocks[:count], self._blocks[count:]
        for start, end, block in ready:
            if block.any():
                self._last_sound = time.monotonic()  # A muted mic still counts as working
            if self.mutes.covers(start, end):
                block = np.zeros_like(block)
            self.level.add(block)
            self.track.append(block)

    def stop(self):
        if self._stream:
            from audio_devices import devices
            try:
                self._stream.stop()
            except Exception:
                pass
            try:
                devices.close(self._stream)
            except Exception:
                pass
        self._stop.set()
        if self._writer.is_alive():
            self._writer.join(2)


class SpeakerChooser:
    """Which speaker the call is playing on, from Windows' per-speaker meters.

    The call app can play on a different speaker than Windows' default (Teams and
    Meet have their own setting), and then the default records silence. At the start,
    a speaker with a call program (a call app or a browser) playing on it wins over a
    default without one. During the meeting, when the recorded speaker has been silent
    for a while and another one has sound, switch to it, but never from a speaker with
    a call program to one without (music on the laptop must not pull the recording away),
    and never from a speaker that has already carried sound from a call program in this
    meeting (a YouTube tab elsewhere must not pull it away during a pause).
    """

    SOUND = 0.01      # Peak level (0-1) that counts as sound
    SILENT_FOR = 10   # Readings of silence on the recorded speaker before looking elsewhere (5 s)
    HEARD = 3         # Readings with sound, within SILENT_FOR, that the other speaker needs
    HOLD = 20         # Readings after a switch before another one (10 s)

    def __init__(self):
        self._sound = {}  # name -> recent readings, True where there was sound
        self._carried = set()  # Speakers that have played sound with a call program on them
        self._since_switch = self.HOLD

    def first(self, default, readings):
        calls = [r for r in readings if r.call_app]
        if not calls or any(r.name == default for r in calls):
            return default
        return max(calls, key=lambda r: r.peak).name

    def switched(self):
        self._since_switch = 0

    def next(self, current, readings):
        """A speaker to switch to, or None to stay."""
        self._since_switch += 1
        for r in readings:
            recent = self._sound.setdefault(r.name, [])
            recent.append(r.peak >= self.SOUND)
            del recent[:-self.SILENT_FOR]
            if r.call_app and r.peak >= self.SOUND:
                self._carried.add(r.name)
        by_name = {r.name: r for r in readings}
        if self._since_switch < self.HOLD or current not in by_name:
            return None
        if any(self._sound[current]) or len(self._sound[current]) < self.SILENT_FOR:
            return None
        here = by_name[current]
        if here.call_app and current in self._carried:
            return None
        candidates = [r for r in readings if r.name != current and sum(self._sound[r.name]) >= self.HEARD
                      and (r.call_app or not here.call_app)]
        if not candidates:
            return None
        best = max(candidates, key=lambda r: (r.call_app, sum(self._sound[r.name])))
        self.switched()
        return best.name


class OutputCapture:
    """What the laptop plays, through PyAudioWPatch's WASAPI loopback.

    The capture spike chose PyAudioWPatch: it kept the exact rate, where
    soundcard ran 0.5-0.7% fast. Loopback delivers nothing while nothing
    plays, so silence is filled from the wall clock to keep this track in
    step with the microphone.

    It follows a change of Windows' default output. PortAudio reads its device
    list once, so the current default comes from Windows (audio_endpoints),
    and PortAudio is restarted on a switch so a newly plugged device is found.
    It also follows the call when it plays on another speaker (SpeakerChooser).
    """

    FOLLOW_SECONDS = 0.5
    STALL_SECONDS = 0.4

    def __init__(self, track, log=print, pa_module=None, default_speaker=None, active_speakers=None):
        self.track, self.level, self._log = track, Level(), log
        self.devices = []  # Every output recorded from, in order
        self.name = None
        self.lost = False  # True while the default output can't be recorded
        self._pa_module = pa_module
        self._speaker_factory = default_speaker
        self._speakers_factory = active_speakers
        self._chooser = SpeakerChooser()
        self._last_default = None
        self._pa = None
        self._stream = None
        self._resample = None
        self._channels = 2
        self._blocks = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._started = None
        self._thread = threading.Thread(target=self._run, name="meeting-output", daemon=True)

    def _speaker(self):
        """A reader of Windows' default speaker for the calling thread."""
        if self._speaker_factory is not None:
            return self._speaker_factory()
        from audio_endpoints import DefaultSpeaker
        return DefaultSpeaker()

    def _speakers(self):
        """A reader of every speaker's level for the calling thread, or None."""
        try:
            if self._speakers_factory is not None:
                return self._speakers_factory()
            from audio_endpoints import ActiveSpeakers
            return ActiveSpeakers()
        except Exception as error:
            self._log(f"Meeting: can't read speaker levels ({type(error).__name__})")
            return None

    def _first_speaker(self):
        """The default output, unless the call is plainly playing on another speaker."""
        default = self._last_default = self._speaker().name()
        speakers = self._speakers()
        try:
            name = self._chooser.first(default, speakers.read()) if speakers else default
        except Exception as error:
            self._log(f"Meeting: can't read speaker levels ({type(error).__name__})")
            name = default
        if name != default:
            self._log("Meeting: a call program plays on another speaker than the default; recording that one")
        return name

    def start(self):
        if self._pa_module is None:
            import pyaudiowpatch
            self._pa_module = pyaudiowpatch
        self._pa = self._pa_module.PyAudio()
        self._open(self._first_speaker())
        self._started = time.monotonic()
        self._thread.start()

    def _open(self, speaker_name):
        devices = list(self._pa.get_loopback_device_info_generator())
        device = next((d for d in devices if d["name"].startswith(speaker_name)), None)
        if device is None:
            # Plugged in after PortAudio started: restart it to see the device.
            self._pa.terminate()
            self._pa = self._pa_module.PyAudio()
            device = next(d for d in self._pa.get_loopback_device_info_generator()
                          if d["name"].startswith(speaker_name))
        speaker = {"name": speaker_name}
        rate = int(device["defaultSampleRate"])
        self._channels = max(1, int(device["maxInputChannels"]))
        self._resample = Resampler(rate)
        channels = self._channels

        def callback(data, frames, time_info, status):
            block = np.frombuffer(data, dtype="<f4").reshape(-1, channels).mean(axis=1)
            with self._lock:
                self._blocks.append(block)
            return (None, self._pa_module.paContinue)

        self._stream = self._pa.open(format=self._pa_module.paFloat32, channels=channels, rate=rate,
                                     input=True, input_device_index=device["index"],
                                     frames_per_buffer=rate // 10, stream_callback=callback)
        self._stream.start_stream()
        self.name = speaker["name"]
        self.devices.append(self.name)
        self._log(f"Meeting: recording output from {self.name}")

    def _close_stream(self):
        if self._stream:
            try:
                self._stream.stop_stream()
                self._stream.close()
            except Exception:
                pass
            self._stream = None

    def _run(self):
        com = None
        try:
            import comtypes
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            com = comtypes
        except Exception:
            pass
        try:
            speaker = self._speaker()
        except Exception as error:
            speaker = None
            self._log(f"Meeting: can't watch the default output ({type(error).__name__})")
        speakers = self._speakers()
        next_check = time.monotonic() + self.FOLLOW_SECONDS
        while not self._stop.wait(0.1):
            self._flush()
            if speaker is None or time.monotonic() < next_check:
                continue
            next_check = time.monotonic() + self.FOLLOW_SECONDS
            self._follow(speaker, speakers)
        self._flush()
        if com is not None:
            try:
                com.CoUninitialize()
            except Exception:
                pass

    def _follow(self, speaker, speakers=None):
        """Switch to Windows' default output if it changed, retry one that failed,
        or move to the speaker the call is playing on."""
        try:
            default = speaker.name()
        except Exception as error:
            self._log(f"Meeting: could not read the default output ({type(error).__name__})")
            return
        name = None
        if default and default != self._last_default:
            self._last_default = name = default
            self._chooser.switched()
            if name != self.name:
                self._log("Meeting: default output changed; following it")
        elif self.lost:
            name = self.name
        elif speakers is not None:
            try:
                name = self._chooser.next(self.name, speakers.read())
            except Exception as error:
                if not getattr(self, "_levels_failed", False):
                    self._log(f"Meeting: can't read speaker levels ({type(error).__name__})")
                self._levels_failed = True
            if name:
                self._log("Meeting: no sound on the recorded speaker but another one is playing; switching to it")
        if not name or (name == self.name and not self.lost):
            return
        self._close_stream()
        self._flush()
        try:
            self._open(name)
            self.lost = False
        except Exception as error:
            if not self.lost:
                self._log(f"Meeting: could not record from the new output ({type(error).__name__})")
            self.lost = True
            self.name = name

    def _flush(self):
        with self._lock:
            blocks, self._blocks = self._blocks, []
        for block in blocks:
            samples = self._resample(block)
            self.level.add(samples)
            self.track.append(samples)
        # No packets while nothing plays: pad so this track keeps time with the mic.
        expected = (time.monotonic() - self._started) * RATE
        if not blocks and expected - len(self.track) > self.STALL_SECONDS * RATE:
            self.track.append_silence(expected - len(self.track) - 0.1 * RATE)
            self.level.rms = 0.0  # Nothing playing: the meter drops instead of holding its last value

    def stop(self):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(2)
        self._close_stream()
        if self._pa:
            try:
                self._pa.terminate()
            except Exception:
                pass


# -- Transcription --------------------------------------------------------------

def _plain_window(model, language):
    """A window recognizer for models without word times: spread words across the window."""
    def window(samples, offset):
        words = model.transcribe(samples, sample_rate=RATE, language=language).split()
        span = len(samples) / RATE
        return [TimedWord(w, offset + span * i / max(1, len(words))) for i, w in enumerate(words)]
    return window


_fallback_lock = threading.Lock()


def _infer_lock(model):
    # Parakeet shares one lock with dictation. Whisper models have none; for them,
    # checking that dictation is idle first is the only guard.
    return getattr(model, "infer_lock", None) or _fallback_lock


class TrackTranscriber:
    """Recognize one track window by window, yielding to dictation."""

    def __init__(self, track, busy):
        self.track, self._busy = track, busy
        self._model = None
        self._transcript = None

    def _bind(self, model, language):
        if model is self._model:
            return
        if self._model is not None:
            raise RuntimeError("The speech model changed during a meeting")
        self._model = model
        if hasattr(model, "windowed_transcript"):
            self._transcript = model.windowed_transcript(RATE, language, cancelled=self._busy)
        else:
            self._transcript = WindowedTranscript(_plain_window(model, language), RATE)
        # Skip silent windows and drop words on silence: the model invents words there,
        # and a listener's mic is silent for much of a call.
        self._transcript.silence = SILENCE_RMS
        # Faint noise for the model only: a speakerphone mic drops to exact zeros between
        # phrases, and the model then loses whole short phrases of speech.
        self._transcript.dither = DITHER_RMS
        self._transcript.fill_gaps = True

    def step(self, model, language, final=False):
        """One pass if the model is free. True when the track is fully transcribed."""
        if model is None or self._busy():
            return False
        self._bind(model, language)
        lock = _infer_lock(model)
        if not lock.acquire(blocking=False):
            return False
        try:
            self._transcript.advance(self.track, final=final)
            return final and self._transcript.complete
        except Cancelled:
            return False  # A dictation take started; try again once it is done.
        finally:
            lock.release()

    @property
    def words(self):
        return list(self._transcript.words) if self._transcript else []

    def done_and_total(self):
        """(samples recognized, samples in the track), for progress."""
        total = len(self.track)
        if self._transcript is None:
            return 0, total
        return (total if self._transcript.complete else min(total, self._transcript.position)), total


def utterances(words, speaker, gap=UTTERANCE_GAP, labels=None):
    """Group a track's words into lines, a new line after a pause or a change of speaker.
    labels: one speaker name per word, replacing speaker."""
    lines = []
    for i, word in enumerate(words):
        if labels is not None:
            speaker = labels[i]
        if lines and lines[-1]["speaker"] == speaker and word.time - lines[-1]["end"] <= gap:
            lines[-1]["words"].append(word.text)
            lines[-1]["end"] = word.time
            lines[-1]["last"] = i
        else:
            lines.append({"speaker": speaker, "start": word.time, "end": word.time, "words": [word.text],
                          "first": i, "last": i})
    return lines


def clock(seconds):
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60:02d}:{rest % 60:02d}"


def spoken_lines(mic_words, others_words, others_heard, labels=None):
    """The transcript's spoken lines in time order, each with its track and word range.
    labels: {"mic" or "others": one speaker label per word}."""
    labels = labels or {}
    lines = []
    for track, words, default in (("mic", mic_words, "Me" if others_heard else "Speaker"),
                                  ("others", others_words, "Others")):
        for line in utterances(words, default, labels=labels.get(track)):
            line["track"] = track
            lines.append(line)
    return sorted(lines, key=lambda line: line["start"])


def render_transcript(meta, mic_words, others_words, others_heard, labels=None, names=None):
    """Markdown transcript. Without sound on the output track (an in-person
    meeting), everyone is on the mic, so it isn't labeled as you. A long manual
    mute gets a marker line, so the gap doesn't look like lost audio.
    labels: {"mic" or "others": one speaker label per word}, from speaker separation
    or the user's moves. names: {label: the name the user gave it}."""
    names = names or {}
    me = "Me" if others_heard else "Speaker"
    mutes = [{"start": a, "muted": b - a} for a, b in meta.get("muted", []) if b - a >= MUTE_MARKER_SECONDS]
    lines = sorted(spoken_lines(mic_words, others_words, others_heard, labels) + mutes,
                   key=lambda line: line["start"])
    started = datetime.fromisoformat(meta["started"])
    out = [f"# {meta['title']}", "",
           f"{started:%Y-%m-%d %H:%M} · {clock(meta.get('duration_seconds', 0))}", ""]
    for line in lines:
        if "muted" in line:
            out.append(f"_[{clock(line['start'])}] {names.get(me, me)} muted for {clock(line['muted'])}_")
        else:
            speaker = names.get(line["speaker"], line["speaker"])
            out.append(f"**[{clock(line['start'])}] {speaker}:** {' '.join(line['words'])}")
        out.append("")
    if not any("words" in line for line in lines):
        out.append("_No speech was recognized._")
        out.append("")
    return "\n".join(out)


# -- Folders --------------------------------------------------------------------

def new_folder(root, started):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    base = f"{started:%Y-%m-%d %H%M}"
    folder, n = root / base, 2
    while folder.exists():
        folder, n = root / f"{base} ({n})", n + 1
    folder.mkdir()
    return folder


def read_meta(folder):
    return json.loads((Path(folder) / "meta.json").read_text(encoding="utf-8"))


def keep_title(folder, meta):
    """Take the title from meta.json: the Meetings page may have renamed the meeting
    since this copy of its meta was read."""
    try:
        meta["title"] = read_meta(folder).get("title", meta.get("title"))
    except (OSError, ValueError):
        pass


def save_meta(folder, meta):
    """write_meta for a recording or transcription in progress, keeping a rename made meanwhile."""
    keep_title(folder, meta)
    write_meta(folder, meta)


def write_meta(folder, meta):
    _write_json(Path(folder) / "meta.json", meta)


def write_words(folder, mic_words, others_words, others_heard):
    """Save the timed words, so speakers can be labeled without recognizing again."""
    _write_json(Path(folder) / "words.json", {
        "others_heard": bool(others_heard),
        "mic": [[round(w.time, 3), w.text] for w in mic_words],
        "others": [[round(w.time, 3), w.text] for w in others_words]})


def read_words(folder):
    """(mic words, others words, others heard) from words.json; OSError or ValueError if unreadable."""
    data = json.loads((Path(folder) / "words.json").read_text(encoding="utf-8"))
    return ([TimedWord(text, time) for time, text in data["mic"]],
            [TimedWord(text, time) for time, text in data["others"]],
            bool(data["others_heard"]))


# -- Speaker names (#44) ---------------------------------------------------------
#
# speakers.json keeps who said each word and the names given to speakers:
#   {"labels": {"others": ["Speaker 1", ...]}, "names": {"Speaker 1": "Alex", "Me": "Scott"},
#    "edited": true once the user moved or merged lines,
#    "asked": true once the user went through Name speakers or said Not now (#126)}
# A track without labels uses its default (Me or Speaker on the mic, Others on the
# other side). transcript.md is rebuilt from words.json and speakers.json after each change.

def read_speakers(folder):
    """{"labels": {track: [label per word]}, "names": {label: name}, "edited": bool, "asked": bool}."""
    try:
        data = json.loads((Path(folder) / "speakers.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    labels = data.get("labels") if isinstance(data.get("labels"), dict) else {}
    names = data.get("names") if isinstance(data.get("names"), dict) else {}
    return {"labels": labels, "names": names, "edited": bool(data.get("edited")),
            "asked": bool(data.get("asked"))}


def write_speakers(folder, data):
    _write_json(Path(folder) / "speakers.json",
                {"labels": data["labels"], "names": data["names"], "edited": bool(data.get("edited")),
                 "asked": bool(data.get("asked"))})


def has_speaker_edits(folder):
    """True when the user named a speaker other than Me, or moved or merged lines:
    Re-transcribe undoes those. Me's name is kept."""
    data = read_speakers(folder)
    return bool(set(data["names"]) - {"Me"}) or data["edited"]


def _labels_for(data, words_by_track):
    return {track: list(data["labels"][track]) for track, words in words_by_track.items()
            if isinstance(data["labels"].get(track), list) and len(data["labels"][track]) == len(words)}


def rebuild_transcript(folder):
    """Write transcript.md from words.json, speakers.json and meta.json."""
    folder = Path(folder)
    mic, others, heard = read_words(folder)
    data = read_speakers(folder)
    labels = _labels_for(data, {"mic": mic, "others": others})
    text = render_transcript(read_meta(folder), mic, others, heard, labels, data["names"])
    (folder / "transcript.md").write_text(text, encoding="utf-8")


def speaker_rows(folder):
    """The meeting page's lines: dicts with start, label, name, text, track, first, last.
    None when the meeting has no word times (recorded before they were kept)."""
    try:
        mic, others, heard = read_words(folder)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    data = read_speakers(folder)
    labels = _labels_for(data, {"mic": mic, "others": others})
    return [{"start": line["start"], "label": line["speaker"],
             "name": data["names"].get(line["speaker"], line["speaker"]),
             "text": " ".join(line["words"]), "track": line["track"],
             "first": line["first"], "last": line["last"]}
            for line in spoken_lines(mic, others, heard, labels)]


def speakers_in(rows):
    """[(label, name)] for every speaker in rows, in order of first appearance."""
    seen = {}
    for row in rows:
        seen.setdefault(row["label"], row["name"])
    return list(seen.items())


def _track_labels(folder, data, track):
    """The labels list for track, filled with its default when it has none yet."""
    mic, others, heard = read_words(folder)
    words = mic if track == "mic" else others
    current = data["labels"].get(track)
    if not isinstance(current, list) or len(current) != len(words):
        default = ("Me" if heard else "Speaker") if track == "mic" else "Others"
        data["labels"][track] = [default] * len(words)
    return data["labels"][track]


def _clean_name(name):
    name = " ".join(str(name).split())[:60]
    if not name:
        raise ValueError("A speaker needs a name")
    return name


def speaker_named(folder, name, besides=None):
    """The label of the speaker already called name (any case), other than besides; else None."""
    for label, existing in speakers_in(speaker_rows(folder) or []):
        if label != besides and existing.casefold() == name.casefold():
            return label
    return None


def name_speaker(folder, label, name):
    """Call a speaker name on every line. A name another speaker already has merges
    the two (the caller confirms first). Returns the label that now has the name."""
    name = _clean_name(name)
    other = speaker_named(folder, name, besides=label)
    if other is not None:
        merge_speakers(folder, label, other)
        return other
    data = read_speakers(folder)
    if name == label:
        data["names"].pop(label, None)
    else:
        data["names"][label] = name
    write_speakers(folder, data)
    rebuild_transcript(folder)
    return label


def merge_speakers(folder, source, target):
    """Every line by source goes to target; source's name is dropped."""
    data = read_speakers(folder)
    for track in ("mic", "others"):
        labels = _track_labels(folder, data, track)
        data["labels"][track] = [target if label == source else label for label in labels]
    data["names"].pop(source, None)
    data["edited"] = True
    write_speakers(folder, data)
    rebuild_transcript(folder)


def move_line(folder, track, first, last, target):
    """One line (track, word indexes first..last) goes to speaker target."""
    data = read_speakers(folder)
    labels = _track_labels(folder, data, track)
    for i in range(max(0, first), min(last, len(labels) - 1) + 1):
        labels[i] = target
    data["edited"] = True
    write_speakers(folder, data)
    rebuild_transcript(folder)


def add_speaker(folder, name):
    """A new speaker called name, with no lines yet. Returns its label (the next free Speaker N)."""
    name = _clean_name(name)
    data = read_speakers(folder)
    used = {row["label"] for row in speaker_rows(folder) or []} | set(data["names"])
    n = 1
    while f"Speaker {n}" in used:
        n += 1
    label = f"Speaker {n}"
    data["names"][label] = name
    write_speakers(folder, data)
    return label


def reset_speakers(folder):
    """Forget labels, moves and names (a new transcript starts over), keeping Me's name."""
    names = read_speakers(folder)["names"]
    write_speakers(folder, {"labels": {}, "names": {"Me": names["Me"]} if "Me" in names else {}})


def set_my_name(folder, name):
    """Call Me name in this meeting (from the name last given to Me in any meeting)."""
    data = read_speakers(folder)
    if data["names"].get("Me") == name:
        return
    data["names"]["Me"] = name
    write_speakers(folder, data)
    rebuild_transcript(folder)


# -- Naming speakers in turn (#126) -----------------------------------------------

SAMPLE_CHARACTERS = 160  # Of a speaker's line shown while naming them
TITLE_FILLER = {"call", "meeting", "sync", "chat", "catch-up", "catchup", "check-in", "checkin", "intro",
                "1:1", "1-1", "1on1", "with", "and", "x", "-", "re:", "vs", "me"}
_NAME_WORD = re.compile(r"[A-Z][A-Za-z'’-]*[a-z][A-Za-z'’-]*")
_DATE = re.compile(r"\d{1,4}(?:[-/.]\d{1,4}){0,2}")


def name_from_title(title, my_name=None):
    """The person a meeting title names, such as "Alex Kim 12-3" or "Call with Alex Kim",
    or None. Your own name, dates and words like call or sync are dropped; what's left must be
    two or three capitalized words, so "Weekly sync" or "SolutionStream coaching" name no one."""
    mine = {part.casefold() for part in str(my_name or "").split()}
    words = []
    for word in re.split(r"[\s/|&+,]+|<>", str(title or "")):
        word = word.strip(".:;()[]\"")
        if not word or word.casefold() in TITLE_FILLER or word.casefold() in mine or _DATE.fullmatch(word):
            continue
        words.append(word)
    if 2 <= len(words) <= 3 and all(_NAME_WORD.fullmatch(word) for word in words):
        return " ".join(words)
    return None


def _sample(text):
    if len(text) <= SAMPLE_CHARACTERS:
        return text
    return text[:SAMPLE_CHARACTERS].rsplit(" ", 1)[0] + "…"


def speakers_to_name(folder):
    """The speakers Name speakers walks through: everyone but Me, the one who says most first.
    Each: label, name, named (bool), start and text of their longest line, and guess, a name
    from the title when there is just one such speaker and they have no name yet."""
    rows = speaker_rows(folder)
    if not rows:
        return []
    said, longest = {}, {}
    for row in rows:
        if row["label"] == "Me":
            continue
        count = len(row["text"].split())
        said[row["label"]] = said.get(row["label"], 0) + count
        if count > len(longest.get(row["label"], {"text": ""})["text"].split()):
            longest[row["label"]] = row
    names = dict(speakers_in(rows))
    found = [{"label": label, "name": names[label], "named": names[label] != label,
              "start": longest[label]["start"], "text": _sample(longest[label]["text"]), "guess": None}
             for label in sorted(said, key=lambda label: -said[label])]
    if len(found) == 1 and not found[0]["named"]:
        names = read_speakers(folder)["names"]
        guess = name_from_title(read_meta(folder).get("title"), names.get("Me"))
        if guess and speaker_named(folder, guess) is None:
            found[0]["guess"] = guess
    return found


def should_ask_names(folder):
    """True when a finished meeting has a speaker other than Me with no name, and the user
    hasn't been through Name speakers or said Not now for it."""
    if read_speakers(folder)["asked"]:
        return False
    return any(not speaker["named"] for speaker in speakers_to_name(folder))


def mark_names_asked(folder):
    """Name speakers was done or put off: the meeting page stops offering it."""
    data = read_speakers(folder)
    if not data["asked"]:
        data["asked"] = True
        write_speakers(folder, data)


def _write_json(path, data):
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    for attempt in range(5):
        try:
            tmp.replace(path)
            return
        except PermissionError:  # Windows: a virus scanner or indexer briefly holds the file
            if attempt == 4:
                raise
            time.sleep(0.05)


def unfinished(root, skip=None):
    """Meetings a crash or quit left before their transcript was written.
    Repairs their WAV headers and marks them interrupted. skip: a folder in use."""
    root = Path(root)
    found = []
    if not root.is_dir():
        return found
    for meta_path in sorted(root.glob("*/meta.json")):
        if skip is not None and meta_path.parent == Path(skip):
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if meta.get("status") not in ("recording", "transcribing", "interrupted"):
            continue
        folder = meta_path.parent
        for name in ("mic.wav", "others.wav"):
            if (folder / name).exists():
                repair_wav(folder / name)
        if meta.get("status") != "interrupted":
            meta["status"] = "interrupted"
            write_meta(folder, meta)
        found.append(folder)
    return found


def stop_speakers(folder):
    """Speaker labeling a quit or crash stopped: it is not restarted; Re-transcribe redoes it."""
    meta = read_meta(folder)
    meta["speakers"] = {"status": "interrupted"}
    write_meta(folder, meta)


def speakers_unfinished(root):
    """Finished meetings whose speaker labels are still to do (a quit or crash stopped them)."""
    found = []
    root = Path(root)
    if not root.is_dir():
        return found
    for meta_path in sorted(root.glob("*/meta.json")):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        speakers = meta.get("speakers")
        if meta.get("status") == "done" and isinstance(speakers, dict) and speakers.get("status") in ("pending", "running"):
            found.append(meta_path.parent)
    return found


# -- Orchestration ------------------------------------------------------------

_finishing = {}  # folder -> MeetingTranscription writing its final transcript
_finishing_lock = threading.Lock()


def transcribe_progress(folder):
    """Fraction of a meeting's audio recognized while its transcript is being finished, else None."""
    with _finishing_lock:
        job = _finishing.get(Path(folder))
    return job.progress() if job else None


class MeetingTranscription:
    """Transcribe a meeting's two tracks and write transcript.md.

    get_model returns the loaded speech model or None; busy is true while
    dictation needs the model. final_model, if given, returns a recognizer for the
    final transcript (Whisper, see meeting_whisper) or None; the speech model's own
    windows are the transcript when there is none.
    """
    _final_model = None

    def __init__(self, folder, mic, others, get_model, busy, language="en", log=print,
                 interval=2.0, others_heard=None, final_model=None):
        self.folder, self._log = Path(folder), log
        self._get_model, self._busy, self._language = get_model, busy, language
        self._final_model = final_model
        self._interval = interval
        self._others_heard = others_heard
        self._tracks = {"mic": TrackTranscriber(mic, busy), "others": TrackTranscriber(others, busy)}
        self._stop_live = threading.Event()

    def live(self):
        """Advance finished windows while recording, until stop_live()."""
        while not self._stop_live.wait(self._interval):
            for transcriber in self._tracks.values():
                try:
                    transcriber.step(self._get_model(), self._language)
                except Exception as error:
                    self._log(f"Meeting: live recognition paused ({type(error).__name__})")

    def stop_live(self):
        self._stop_live.set()

    def progress(self):
        done = total = 0
        for transcriber in self._tracks.values():
            d, t = transcriber.done_and_total()
            done, total = done + d, total + t
        return done / total if total else 0.0

    def finish(self, meta, stopped=lambda: False):
        """Final windows of both tracks, waiting for dictation if needed; writes the transcript."""
        with _finishing_lock:
            _finishing[self.folder] = self
        try:
            return self._finish(meta, stopped)
        finally:
            with _finishing_lock:
                _finishing.pop(self.folder, None)

    def _final_recognizer(self):
        """Whisper for the final transcript, or None to keep the speech model's windows."""
        if self._final_model is None:
            return None
        try:
            return self._final_model()
        except Exception as error:
            self._log(f"Meeting: Whisper unavailable ({type(error).__name__}); using the speech model")
            return None

    def _finish(self, meta, stopped):
        recognizer = self._final_recognizer()
        live_tracks = self._tracks
        if recognizer is not None:
            from meeting_whisper import WhisperTrackTranscriber
            self._log(f"Meeting: writing the transcript with Whisper on {recognizer.device}")
            self._tracks = {name: WhisperTrackTranscriber(transcriber.track, self._busy, recognizer, SILENCE_RMS)
                            for name, transcriber in live_tracks.items()}
        try:
            pending = dict(self._tracks)
            while pending and not stopped():
                for name in list(pending):
                    try:
                        done = pending[name].step(self._get_model(), self._language, final=True)
                    except Exception as error:
                        if recognizer is None:
                            raise
                        # Whisper failed mid-meeting: the speech model writes the whole transcript.
                        self._log(f"Meeting: Whisper failed ({type(error).__name__}); using the speech model")
                        recognizer.close()
                        recognizer = None
                        self._tracks = live_tracks
                        pending = dict(self._tracks)
                        break
                    if done:
                        del pending[name]
                if pending:
                    time.sleep(0.25)
        finally:
            if recognizer is not None:
                recognizer.close()
        if pending:
            return False
        heard = self._others_heard
        if heard is None:
            heard = _heard(self._tracks["others"].track)
        keep_title(self.folder, meta)  # Renamed while recording or transcribing
        mic_words, others_words = self._tracks["mic"].words, self._tracks["others"].words
        # A new transcript starts speakers over; only the name given to Me carries on.
        mine = read_speakers(self.folder)["names"].get("Me")
        names = {"Me": mine} if mine else {}
        text = render_transcript(meta, mic_words, others_words, heard, names=names)
        try:
            write_words(self.folder, mic_words, others_words, heard)
            write_speakers(self.folder, {"labels": {}, "names": names})
            meta["speakers"] = {"status": "pending"}
        except OSError as error:
            self._log(f"Meeting: could not save word times ({type(error).__name__})")
            meta["speakers"] = {"status": "failed"}
        (self.folder / "transcript.md").write_text(text, encoding="utf-8")
        return True


def _heard(track, block=1600):
    """Whether a finished track has sound in at least HEARD_FRACTION of its blocks."""
    total = heard = 0
    for start in range(0, len(track), block * 50):
        chunk = track[start:start + block * 50]
        usable = len(chunk) // block * block
        if not usable:
            continue
        rms = np.sqrt(np.mean(np.square(chunk[:usable].reshape(-1, block)), axis=1))
        total += len(rms)
        heard += int((rms >= SILENCE_RMS).sum())
    return total > 0 and heard / total >= HEARD_FRACTION


class MeetingSession:
    """One meeting from Start to transcript."""

    def __init__(self, root, get_model, busy, mic_device=None, language="en", log=print,
                 on_done=lambda folder, ok: None, mic_factory=MicCapture, output_factory=OutputCapture,
                 clock_now=datetime.now, dictating=lambda: False, final_model=None):
        self.started = clock_now().replace(microsecond=0)
        self._final_model = final_model
        self.folder = new_folder(root, self.started)
        self._log, self._on_done = log, on_done
        self._get_model, self._busy, self._language = get_model, busy, language
        self.meta = {"title": "Untitled", "started": self.started.isoformat(), "duration_seconds": 0,
                     "status": "recording", "mic_device": None, "output_devices": []}
        write_meta(self.folder, self.meta)
        self.mic_track = WavTrack(self.folder / "mic.wav")
        self.others_track = WavTrack(self.folder / "others.wav")
        self.mutes = Mutes(dictating)
        self.mic = mic_factory(self.mic_track, mic_device, log, mutes=self.mutes)
        self.output = output_factory(self.others_track, log)
        self._t0 = None
        self._closing = threading.Event()
        self.finished = threading.Event()
        self._transcription = None
        self._live_thread = None

    @property
    def elapsed(self):
        return 0 if self._t0 is None else time.monotonic() - self._t0

    def levels(self):
        """(me, others) on a 0-1 scale for the chip's meters; speech is roughly 0.01-0.05 RMS."""
        scale = lambda rms: min(1.0, rms * 25.0)
        return scale(self.mic.level.rms), scale(self.output.level.rms)

    def devices(self):
        """(mic, speaker, hint) for the chip. The hint is set when they are different
        hardware: if the call plays out loud, the mic (and dictation) may hear it."""
        from audio_endpoints import same_device
        mic, speaker = getattr(self.mic, "name", None), getattr(self.output, "name", None)
        hint = None
        if mic and speaker and not same_device(mic, speaker):
            hint = "Separate mic and speaker: if the call plays out loud, dictation may hear it."
        return mic, speaker, hint

    @property
    def muted(self):
        return self.mutes.manual

    def set_muted(self, on):
        """Leave the mic out of the meeting, or bring it back. The other side keeps recording."""
        if bool(on) == self.muted or self._t0 is None:
            return
        self.mutes.set_manual(on)
        self._save_mutes()
        self._log(f"Meeting: mic {'muted' if on else 'unmuted'}")

    def _save_mutes(self, until=None):
        origin = getattr(self.mic, "_started", None) or self._t0
        spans = self.mutes.manual_spans(origin, until or time.monotonic())
        if spans:
            self.meta["muted"] = spans
            save_meta(self.folder, self.meta)

    @property
    def problem(self):
        """A short message for the chip, or None."""
        if getattr(self.output, "lost", False):
            return "Not recording the other side"
        if self.muted:
            return None
        if getattr(self.mic, "silent", False):
            return "No sound from your mic"
        return "Not hearing the other side" if self._others_quiet() else None

    def _others_quiet(self, now=None):
        """True when you've talked within OTHERS_QUIET_SECONDS but nothing came from the other side."""
        t0 = getattr(self, "_t0", None)
        now = time.monotonic() if now is None else now
        if t0 is None or now - t0 < OTHERS_QUIET_SECONDS:
            return False
        others = self.output.level.last_heard or t0
        me = self.mic.level.last_heard
        return now - others >= OTHERS_QUIET_SECONDS and me is not None and now - me < OTHERS_QUIET_SECONDS

    def start(self):
        self.mic.start()
        try:
            self.output.start()
        except Exception:
            self.mic.stop()
            raise
        self._t0 = time.monotonic()
        self.meta.update(mic_device=self.mic.name, output_devices=[self.output.name])
        save_meta(self.folder, self.meta)
        self._transcription = MeetingTranscription(self.folder, self.mic_track, self.others_track,
                                                   self._get_model, self._busy, self._language, self._log,
                                                   final_model=self._final_model)
        self._live_thread = threading.Thread(target=self._transcription.live, name="meeting-live", daemon=True)
        self._live_thread.start()

    def _stop_capture(self):
        stopped = time.monotonic()
        self.mic.stop()
        self.output.stop()
        if self._t0 is not None:
            self._save_mutes(until=stopped)
        self.meta.update(duration_seconds=round(max(self.mic_track.seconds, self.others_track.seconds), 1),
                         output_devices=list(getattr(self.output, "devices", [])))

    def stop(self):
        """Stop recording and transcribe the rest in the background."""
        self._stop_capture()
        self._transcription.stop_live()
        self.meta["status"] = "transcribing"
        save_meta(self.folder, self.meta)
        heard = self.output.level.heard_fraction >= HEARD_FRACTION
        self._transcription._others_heard = heard
        threading.Thread(target=self._finish, name="meeting-finish", daemon=True).start()

    def _finish(self):
        if self._live_thread:
            self._live_thread.join()
        ok = False
        try:
            ok = self._transcription.finish(self.meta, self._closing.is_set)
            if ok:
                self.meta["status"] = "done"
        except Exception as error:
            self._log(f"Meeting: transcription failed ({type(error).__name__})")
            self.meta["status"] = "failed"
        if not ok and self.meta["status"] != "failed":
            self.meta["status"] = "interrupted"  # Quit first; Re-transcribe finishes it.
        self._close_tracks()
        save_meta(self.folder, self.meta)
        self.finished.set()
        self._on_done(self.folder, ok)

    def _close_tracks(self):
        self.mic_track.close()
        self.others_track.close()

    def abandon(self):
        """App is quitting: keep the audio; Re-transcribe writes the transcript later."""
        self._closing.set()
        if self.meta["status"] == "recording":
            self._stop_capture()
            if self._transcription:
                self._transcription.stop_live()
            self.meta["status"] = "interrupted"
            self._close_tracks()
            save_meta(self.folder, self.meta)


def transcribe_folder(folder, get_model, busy, language="en", log=print, stopped=lambda: False,
                      final_model=None):
    """Transcribe a meeting from its WAV or Opus files (Re-transcribe). An imported
    meeting has no Others track, and its audio is read first if a quit interrupted that."""
    folder = Path(folder)
    meta = read_meta(folder)
    mic = others = None
    try:
        from meeting_import import needs_reading, read_audio
        if needs_reading(folder):
            read_audio(folder, log)
            meta = read_meta(folder)
        mic = open_track(track_file(folder, "mic") or folder / "mic.wav")
        others_path = track_file(folder, "others")
        if others_path is None and meta.get("imported"):
            others = ArrayTrack(np.zeros(0, dtype="<i2"))
        else:
            others = open_track(others_path or folder / "others.wav")
        meta["duration_seconds"] = round(max(mic.seconds, others.seconds), 1)
        meta["status"] = "transcribing"
        save_meta(folder, meta)
        job = MeetingTranscription(folder, mic, others, get_model, busy, language, log,
                                   final_model=final_model)
        ok = job.finish(meta, stopped)
        meta["status"] = "done" if ok else "interrupted"
    except Exception as error:
        log(f"Meeting: transcription failed ({type(error).__name__})")
        meta["status"] = "failed"
        ok = False
    finally:
        for track in (mic, others):
            if track is not None:
                track.close()
    save_meta(folder, meta)
    return ok


# -- Library: the Meetings page ---------------------------------------------------

LINE = re.compile(r"^\*\*\[(?P<time>[\d:]+)\] (?P<speaker>[^:*]+):\*\* (?P<text>.*)$")
BUSY = ("recording", "transcribing")


def list_meetings(root):
    """Every meeting folder under root with a readable meta.json, newest first.
    Each item: folder, title, started (datetime), duration (seconds), status."""
    root = Path(root)
    found = []
    if not root.is_dir():
        return found
    for meta_path in root.glob("*/meta.json"):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            started = datetime.fromisoformat(meta["started"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        found.append({"folder": meta_path.parent, "title": meta.get("title") or "Untitled",
                      "started": started, "duration": meta.get("duration_seconds") or 0,
                      "status": meta.get("status", "done")})
    found.sort(key=lambda item: item["started"], reverse=True)
    return found


def display_title(item):
    """An untitled meeting is named by its start time, so a list of them stays readable."""
    if item["title"] in ("", "Untitled"):
        return f"Untitled · {item['started']:%I:%M %p}".replace("· 0", "· ")
    return item["title"]


def day_label(started, today):
    """Group heading: Today, Nov 24 / Yesterday, Nov 23 / Friday, Nov 21 / Nov 3, 2025."""
    day = started.date()
    month_day = f"{started:%b} {day.day}"
    if day == today:
        return f"Today, {month_day}"
    if (today - day).days == 1:
        return f"Yesterday, {month_day}"
    if day.year == today.year:
        return f"{started:%A}, {month_day}"
    return f"{month_day}, {day.year}"


def read_transcript(folder):
    try:
        return (Path(folder) / "transcript.md").read_text(encoding="utf-8")
    except OSError:
        return None


def transcript_lines(text, limit=None):
    """(time, speaker, text) for each spoken line of a transcript.md."""
    lines = []
    for raw in (text or "").splitlines():
        match = LINE.match(raw.strip())
        if match:
            lines.append((match["time"], match["speaker"], match["text"]))
            if limit and len(lines) >= limit:
                break
    return lines


def snippet(item, query, context=40):
    """Why a meeting matched on its transcript: (speaker, before, hit, after) from the first
    spoken line containing query, trimmed to about context characters each side. None when
    the title matches (no explanation needed), the query is empty, or nothing matches."""
    query = query.strip()
    if not query or query.lower() in display_title(item).lower():
        return None
    for _time, speaker, text in transcript_lines(read_transcript(item["folder"])):
        at = text.lower().find(query.lower())
        if at < 0:
            continue
        before, hit, after = text[:at], text[at:at + len(query)], text[at + len(query):]
        if len(before) > context:
            tail = before[-context:]
            # Start at a word boundary; the text before the hit keeps its own trailing space.
            before = "\u2026" + (tail.split(" ", 1)[-1] if " " in tail.rstrip() else tail)
        if len(after) > context:
            after = after[:context].rsplit(" ", 1)[0] + "\u2026"
        return speaker, before, hit, after
    return None


def matches(item, query):
    """Case-insensitive match on the title or the transcript text."""
    query = query.strip().lower()
    if not query:
        return True
    if query in display_title(item).lower():
        return True
    text = read_transcript(item["folder"])
    return bool(text) and query in text.lower()


def rename_meeting(folder, title):
    """Set the title in meta.json and the transcript's heading. Folder names stay date-based."""
    title = " ".join(title.split())[:120]
    if not title:
        raise ValueError("A meeting needs a title")
    folder = Path(folder)
    meta = read_meta(folder)
    meta["title"] = title
    write_meta(folder, meta)
    text = read_transcript(folder)
    if text is not None and text.startswith("# "):
        rest = text.split("\n", 1)[1] if "\n" in text else ""
        (folder / "transcript.md").write_text(f"# {title}\n{rest}", encoding="utf-8")
    return meta


FOLDER_TITLE_LENGTH = 60  # Characters of the title in a folder name, so paths stay short


def folder_title(title):
    """title made safe for a Windows folder name: no \\ / : * ? " < > | or control
    characters, single spaces, no trailing dots or spaces, at most FOLDER_TITLE_LENGTH."""
    cleaned = "".join(" " if c in '\\/:*?"<>|' or ord(c) < 32 else c for c in str(title))
    cleaned = " ".join(cleaned.split())[:FOLDER_TITLE_LENGTH]
    return cleaned.rstrip(". ")


def titled_name(meta):
    """The folder name for a meeting: its date and time, then its title (#57).
    Untitled meetings keep the date-only name."""
    base = f"{datetime.fromisoformat(meta['started']):%Y-%m-%d %H%M}"
    title = folder_title(meta.get("title", ""))
    return f"{base} {title}" if title and title != "Untitled" else base


def misnamed_folders(root):
    """Meeting folders under root whose name isn't the one their title gives (#57).
    A folder already renamed to "<name> (2)" because the name was taken counts as named."""
    stale = []
    for item in list_meetings(root):
        folder = item["folder"]
        try:
            name = titled_name(read_meta(folder))
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if folder.name != name and not re.fullmatch(re.escape(name) + r" \(\d+\)", folder.name):
            stale.append(folder)
    return stale


def retitle_folder(folder):
    """Rename a meeting's folder to match its title. Returns the folder's path now.
    OSError when Windows refuses (a file in it is open); the folder keeps its name."""
    folder = Path(folder)
    name = titled_name(read_meta(folder))
    if folder.name == name:
        return folder
    target, n = folder.with_name(name), 2
    while target.exists() and target != folder:
        target, n = folder.with_name(f"{name} ({n})"), n + 1
    if folder.name == target.name:
        return folder
    for attempt in range(5):
        try:
            folder.rename(target)
            return target
        except PermissionError:  # A virus scanner or the indexer briefly holds a file
            if attempt == 4:
                raise
            time.sleep(0.1)


def trash_folder(folder):
    """Move a meeting folder to the Recycle Bin. Returns True when it is gone."""
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT),
                    ("pFrom", wintypes.LPCWSTR), ("pTo", wintypes.LPCWSTR),
                    ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]

    FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 3, 0x4, 0x10, 0x40, 0x400
    folder = Path(folder).resolve()
    op = SHFILEOPSTRUCTW(wFunc=FO_DELETE, pFrom=str(folder) + "\0",
                         fFlags=FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO | FOF_NOERRORUI)
    result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return result == 0 and not op.fAnyOperationsAborted and not folder.exists()


def same_folder(a, b):
    """True when a and b name the same folder, ignoring case and trailing slashes."""
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return str(a).rstrip("\\/").lower() == str(b).rstrip("\\/").lower()


def move_meetings(source, dest, skip=lambda folder: False):
    """Move every meeting folder from source into dest, keeping its name, or adding " (2)"
    when dest already has one. skip(folder) leaves a folder in use where it is.
    Returns (moved, failed) counts."""
    import shutil
    source, dest = Path(source), Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    moved = failed = 0
    if not source.is_dir() or same_folder(source, dest):
        return moved, failed
    for meta_path in sorted(source.glob("*/meta.json")):
        folder = meta_path.parent
        if skip(folder):
            failed += 1
            continue
        target, n = dest / folder.name, 2
        while target.exists():
            target, n = dest / f"{folder.name} ({n})", n + 1
        try:
            shutil.move(str(folder), str(target))
            moved += 1
        except OSError:
            failed += 1
    return moved, failed
