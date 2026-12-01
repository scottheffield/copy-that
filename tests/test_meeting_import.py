"""Importing a recording as a meeting (#45)."""
import json
import os
import struct
import wave
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

import meeting_import
import meetings
from meeting_import import ImportFailed, create, mp4_times, needs_reading, probe, read_audio
from meetings import RATE, transcribe_folder
from tests.test_meetings import FakeModel, tone

STARTED = datetime(2026, 12, 1, 10, 6, 47)


def box(kind, body):
    return struct.pack(">I4s", 8 + len(body), kind) + body


def m4a(path, created_utc, seconds, version=0):
    """A file with just the boxes mp4_times reads: ftyp, then moov holding mvhd."""
    stamp = int((created_utc - datetime(1904, 1, 1, tzinfo=timezone.utc)).total_seconds()) if created_utc else 0
    if version == 1:
        times = struct.pack(">QQIQ", stamp, stamp, 1000, int(seconds * 1000))
    else:
        times = struct.pack(">IIII", stamp, stamp, 1000, int(seconds * 1000))
    mvhd = box(b"mvhd", bytes([version, 0, 0, 0]) + times + bytes(80))
    path.write_bytes(box(b"ftyp", b"3gp4\0\0\0\0isom3gp4") + box(b"moov", box(b"trak", bytes(16)) + mvhd)
                     + box(b"mdat", bytes(64)))
    return path


def write_wav(path, samples, rate=RATE, channels=1):
    pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())
    return path


def media_foundation_like(source, target):
    """Stands in for Media Foundation: a 16 kHz mono WAV, here just a copy of a WAV source."""
    with wave.open(str(source), "rb") as src, wave.open(str(target), "wb") as out:
        out.setparams(src.getparams())
        out.writeframes(src.readframes(src.getnframes()))


@pytest.mark.parametrize("version", [0, 1])
def test_m4a_recording_time_and_length_come_from_its_movie_header(tmp_path, version):
    utc = datetime(2026, 12, 1, 17, 6, 47, tzinfo=timezone.utc)
    when, seconds = mp4_times(m4a(tmp_path / "Voice 001.m4a", utc, 3857.86, version))
    assert when == utc
    assert seconds == pytest.approx(3857.86)


def test_probe_gives_the_m4a_time_in_local_time(tmp_path):
    utc = datetime(2026, 12, 1, 17, 6, 47, tzinfo=timezone.utc)
    info = probe(m4a(tmp_path / "Panel.m4a", utc, 60))
    assert info["started"] == utc.astimezone().replace(tzinfo=None)
    assert info["duration"] == pytest.approx(60)


def test_an_m4a_without_a_recording_time_uses_the_file_time(tmp_path):
    path = m4a(tmp_path / "Voice.m4a", None, 90)
    os.utime(path, (STARTED.timestamp(), STARTED.timestamp()))
    assert probe(path)["started"] == STARTED - timedelta(seconds=90)


def test_other_formats_start_at_the_file_time_less_their_length(tmp_path):
    path = write_wav(tmp_path / "talk.wav", tone(2.0))
    os.utime(path, (STARTED.timestamp(), STARTED.timestamp()))
    info = probe(path)
    assert info["duration"] == pytest.approx(2.0)
    assert info["started"] == STARTED - timedelta(seconds=2)


def test_garbage_is_not_an_m4a(tmp_path):
    path = tmp_path / "broken.m4a"
    path.write_bytes(b"\xff" * 100)
    assert mp4_times(path) == (None, None)


def imported(tmp_path, seconds=3.0, title="Durable Panel Event"):
    source = write_wav(tmp_path / "Voice 001.wav", tone(seconds))
    root = tmp_path / "meetings"
    folder = create(root, source, title, STARTED, seconds)
    return source, folder


def test_create_makes_a_titled_folder_waiting_for_its_audio(tmp_path):
    source, folder = imported(tmp_path)
    assert folder.name == "2026-12-01 1006 Durable Panel Event"
    meta = meetings.read_meta(folder)
    assert meta["status"] == "transcribing"
    assert meta["started"] == "2026-12-01T10:06:47"
    assert meta["imported"] == {"file": str(source), "name": "Voice 001.wav"}
    assert needs_reading(folder)


def test_read_audio_writes_the_mic_track_and_cleans_up(tmp_path):
    _source, folder = imported(tmp_path, seconds=3.0)
    seconds = read_audio(folder, log=lambda m: None, decode=media_foundation_like)
    assert seconds == pytest.approx(3.0)
    assert sorted(p.name for p in folder.iterdir()) == ["meta.json", "mic.wav"]
    track = meetings.open_track(folder / "mic.wav")  # The plain 44-byte header meeting tracks use
    assert len(track) == 3 * RATE
    np.testing.assert_allclose(track[:200], tone(3.0)[:200], atol=1e-3)
    track.close()
    assert meetings.read_meta(folder)["duration_seconds"] == 3.0
    assert not needs_reading(folder)


@pytest.mark.parametrize("problem", ["fails", "stereo", "empty"])
def test_a_file_that_cannot_be_read_raises_a_plain_message_and_leaves_no_parts(tmp_path, problem):
    _source, folder = imported(tmp_path)

    def decode(source, target):
        if problem == "fails":
            raise OSError("Media Foundation said no")
        samples = np.zeros(0 if problem == "empty" else RATE * 2, dtype=np.float32)
        write_wav(target, samples, channels=2 if problem == "stereo" else 1)

    with pytest.raises(ImportFailed) as failed:
        read_audio(folder, log=lambda m: None, decode=decode)
    assert str(failed.value) == meeting_import.UNREADABLE
    assert sorted(p.name for p in folder.iterdir()) == ["meta.json"]
    assert meeting_import.reading_progress(folder) is None


def test_a_moved_file_says_where_it_was(tmp_path):
    source, folder = imported(tmp_path)
    source.unlink()
    with pytest.raises(ImportFailed, match="isn't there any more"):
        read_audio(folder, log=lambda m: None, decode=media_foundation_like)


def test_reading_progress_follows_the_decoded_file(tmp_path):
    _source, folder = imported(tmp_path, seconds=4.0)
    seen = []

    def decode(source, target):
        write_wav(target, tone(2.0))  # Half of the expected 4 s so far
        seen.append(meeting_import.reading_progress(folder))
        media_foundation_like(source, target)

    read_audio(folder, log=lambda m: None, decode=decode)
    assert seen[0] == pytest.approx(0.5, abs=0.01)
    assert meeting_import.reading_progress(folder) is None


def test_an_imported_meeting_transcribes_as_one_room_track(tmp_path):
    _source, folder = imported(tmp_path, seconds=3.0)
    read_audio(folder, log=lambda m: None, decode=media_foundation_like)
    model = FakeModel()
    assert transcribe_folder(folder, lambda: model, lambda: False, log=lambda m: None)
    meta = meetings.read_meta(folder)
    assert meta["status"] == "done" and meta["duration_seconds"] == 3.0
    words = json.loads((folder / "words.json").read_text(encoding="utf-8"))
    assert words["mic"] and words["others"] == [] and words["others_heard"] is False
    text = (folder / "transcript.md").read_text(encoding="utf-8")
    assert text.startswith("# Durable Panel Event") and "Speaker:**" in text and "Me:**" not in text
    assert not (folder / "others.wav").exists()


def test_re_transcribe_reads_an_import_a_quit_interrupted(tmp_path, monkeypatch):
    _source, folder = imported(tmp_path, seconds=2.0)
    assert meetings.unfinished(tmp_path / "meetings") == [folder]  # Marked at the next launch
    monkeypatch.setattr(meeting_import, "_decode", media_foundation_like)
    model = FakeModel()
    assert transcribe_folder(folder, lambda: model, lambda: False, log=lambda m: None)
    assert meetings.read_meta(folder)["status"] == "done"
    assert (folder / "mic.wav").exists() and not needs_reading(folder)


def test_media_foundation_reads_a_wav(tmp_path):
    """The real decoder, where Windows has Media Foundation (not every CI image does)."""
    source = write_wav(tmp_path / "talk.wav", tone(2.0, rate=44100), rate=44100)
    target = tmp_path / "out.wav"
    try:
        meeting_import._decode(source, target)
    except Exception as error:
        pytest.skip(f"Media Foundation unavailable ({type(error).__name__})")
    with wave.open(str(target), "rb") as out:
        assert (out.getframerate(), out.getnchannels(), out.getsampwidth()) == (RATE, 1, 2)
        assert abs(out.getnframes() - 2 * RATE) < RATE // 10


def test_typed_recording_times(tmp_path):
    from ui.import_dialog import parse_when, recorded_line, when_text
    assert when_text(STARTED) == "Dec 1, 2026 10:06 AM"
    assert parse_when(when_text(STARTED)) == STARTED.replace(second=0)
    assert parse_when("2026-12-01 14:30") == datetime(2026, 12, 1, 14, 30)
    assert parse_when("12/1/2026 2:30 PM") == datetime(2026, 12, 1, 14, 30)
    assert parse_when("Dec 1, 2026 at 2:30 pm") == datetime(2026, 12, 1, 14, 30)
    assert parse_when("yesterday") is None
    assert recorded_line(STARTED, 3857.9) == "Dec 1, 2026 · 10:06 AM · 1:04:17"
