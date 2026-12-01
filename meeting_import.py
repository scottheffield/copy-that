"""Import a recording from a phone or elsewhere as a meeting (#45).

The file is decoded by Windows Media Foundation, which reads AAC (.m4a), MP3,
WAV and FLAC on Windows 10 and 11 with nothing extra installed. It becomes the
meeting's mic track at 16 kHz mono, the same as a meeting recorded in the room:
one mixed track, no Others, speakers numbered until named. The original file is
left where it was and not copied.

A new meeting folder holds only meta.json until the audio is read. meta.json
names the source file, so if the app quits while reading, Re-transcribe reads it
again (meetings.transcribe_folder).
"""
import os
import struct
import threading
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path

from meetings import (RATE, WavTrack, new_folder, read_meta, retitle_folder, track_file,
                      write_meta)

IMPORT_TYPES = (".m4a", ".mp3", ".wav", ".flac")
FILE_TYPES = [("Audio recordings", " ".join(f"*{t}" for t in IMPORT_TYPES)), ("All files", "*.*")]
UNREADABLE = "Couldn't read this file. CopyThat imports .m4a, .mp3, .wav and .flac recordings."
COPY_BLOCK = RATE * 60  # Samples moved at a time from the decoded file into the track

_MP4_EPOCH = datetime(1904, 1, 1, tzinfo=timezone.utc)
_reading = {}  # folder: (decoded file, bytes expected), while Media Foundation reads a file
_reading_lock = threading.Lock()


class ImportFailed(Exception):
    """A recording that can't be imported; str() is the message for the user."""


# -- Before importing: what the dialog shows ------------------------------------

def _mp4_boxes(f, end):
    """(type, start of the box's contents, end of the box) for each box up to end."""
    while f.tell() + 8 <= end:
        start = f.tell()
        size, kind = struct.unpack(">I4s", f.read(8))
        if size == 1:
            size = struct.unpack(">Q", f.read(8))[0]
        elif size == 0:
            size = end - start
        if size < 8 or start + size > end:
            return
        yield kind, f.tell(), start + size
        f.seek(start + size)


def mp4_times(path):
    """(recorded at as UTC datetime or None, seconds or None) from an .m4a's movie header.
    Phones write the time recording started; 0 means the recorder left it out."""
    try:
        with open(path, "rb") as f:
            end = os.fstat(f.fileno()).st_size
            for kind, body, box_end in _mp4_boxes(f, end):
                if kind != b"moov":
                    continue
                for inner, inner_body, _ in _mp4_boxes(f, box_end):
                    if inner != b"mvhd":
                        continue
                    f.seek(inner_body)
                    version = f.read(4)[0]
                    if version == 1:
                        created, _modified, scale, length = struct.unpack(">QQIQ", f.read(28))
                    else:
                        created, _modified, scale, length = struct.unpack(">IIII", f.read(16))
                    when = _MP4_EPOCH + timedelta(seconds=created) if created else None
                    if when is not None and when.year < 2000:
                        when = None
                    return when, (length / scale if scale else None)
                return None, None
    except (OSError, struct.error, IndexError, OverflowError):
        pass
    return None, None


def probe(path):
    """{"started": local datetime, "duration": seconds or None} for the import dialog.
    The start is the recording time in an .m4a; otherwise the file's modified time,
    less its length, since a recorder writes the file last when it stops."""
    path = Path(path)
    when, seconds = (mp4_times(path) if path.suffix.lower() in (".m4a", ".mp4") else (None, None))
    if seconds is None:
        try:
            import soundfile
            seconds = soundfile.info(str(path)).duration
        except Exception:
            seconds = None
    if when is not None:
        started = when.astimezone().replace(tzinfo=None)
    else:
        started = datetime.fromtimestamp(path.stat().st_mtime) - timedelta(seconds=seconds or 0)
    return {"started": started.replace(microsecond=0), "duration": seconds}


# -- Importing --------------------------------------------------------------------

def create(root, source, title, started, duration=None):
    """A new meeting folder for source, named for its title. It holds meta.json only;
    read_audio fills in the track. Returns the folder."""
    source = Path(source)
    folder = new_folder(root, started)
    write_meta(folder, {"title": " ".join(title.split())[:120] or "Untitled",
                        "started": started.isoformat(timespec="seconds"),
                        "duration_seconds": round(duration or 0, 1),
                        "status": "transcribing",
                        "imported": {"file": str(source), "name": source.name}})
    try:
        return retitle_folder(folder)
    except OSError:
        return folder


def _decode(source, target):
    """Media Foundation: source, in any format Windows reads, to a 16 kHz mono 16-bit WAV."""
    from winrt.windows.media.mediaproperties import AudioEncodingQuality, MediaEncodingProfile
    from winrt.windows.media.transcoding import MediaTranscoder
    from winrt.windows.storage import CreationCollisionOption, StorageFile, StorageFolder
    infile = StorageFile.get_file_from_path_async(str(Path(source).resolve())).get()
    folder = StorageFolder.get_folder_from_path_async(str(Path(target).parent.resolve())).get()
    outfile = folder.create_file_async(Path(target).name, CreationCollisionOption.REPLACE_EXISTING).get()
    profile = MediaEncodingProfile.create_wav(AudioEncodingQuality.LOW)
    profile.audio.sample_rate = RATE
    profile.audio.channel_count = 1
    profile.audio.bits_per_sample = 16
    prepared = MediaTranscoder().prepare_file_transcode_async(infile, outfile, profile).get()
    if not prepared.can_transcode:
        raise ImportFailed(UNREADABLE)
    prepared.transcode_async().get()


def read_audio(folder, log=print, decode=None):
    """Decode the meeting's source file into mic.wav. ImportFailed if it can't be read.

    Media Foundation's WAV has a longer header than a meeting track, so it goes to
    import.part.wav first and is copied into mic.wav, which appears only when whole."""
    folder = Path(folder)
    decode = decode or _decode
    meta = read_meta(folder)
    source = Path(meta["imported"]["file"])
    if not source.is_file():
        raise ImportFailed(f"The recording isn't there any more: {source}")
    part = folder / "import.part.wav"
    track_part = folder / "mic.part.wav"
    expected = int((meta.get("duration_seconds") or 0) * RATE * 2)
    with _reading_lock:
        _reading[folder] = (part, expected)
    try:
        try:
            decode(source, part)
            with wave.open(str(part), "rb") as decoded:
                if (decoded.getframerate(), decoded.getnchannels(), decoded.getsampwidth()) != (RATE, 1, 2):
                    raise ImportFailed(UNREADABLE)
                frames = decoded.getnframes()
                if not frames:
                    raise ImportFailed(UNREADABLE)
                track = WavTrack(track_part)
                try:
                    import numpy as np
                    while True:
                        pcm = decoded.readframes(COPY_BLOCK)
                        if not pcm:
                            break
                        track.append(np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768)
                finally:
                    track.close()
        except ImportFailed:
            raise
        except Exception as error:
            log(f"Meeting: could not read {source.suffix or 'the'} recording ({type(error).__name__}: {error})")
            raise ImportFailed(UNREADABLE) from error
        track_part.replace(folder / "mic.wav")
    finally:
        with _reading_lock:
            _reading.pop(folder, None)
        for leftover in (part, track_part):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass
    meta = read_meta(folder)
    meta["duration_seconds"] = round(frames / RATE, 1)
    write_meta(folder, meta)
    log(f"Meeting: read {source.suffix} recording into {folder.name} ({frames / RATE:.0f}s of audio)")
    return frames / RATE


def needs_reading(folder):
    """True for an imported meeting whose audio hasn't been read yet."""
    folder = Path(folder)
    try:
        imported = read_meta(folder).get("imported")
    except (OSError, ValueError):
        return False
    return bool(imported) and track_file(folder, "mic") is None


def reading_progress(folder):
    """Fraction of the file read while Media Foundation decodes it, else None."""
    with _reading_lock:
        job = _reading.get(Path(folder))
    if job is None:
        return None
    part, expected = job
    try:
        size = part.stat().st_size
    except OSError:
        return 0.0
    return min(0.99, size / expected) if expected else 0.0
