"""Whisper writes a meeting's final transcript: chunks, silence, fallback to the speech model."""
from datetime import datetime
from types import SimpleNamespace

import numpy as np

import meetings
import meeting_whisper
from meeting_whisper import WhisperRecognizer, WhisperTrackTranscriber, chunk_end
from meetings import RATE, SILENCE_RMS, ArrayTrack, new_folder, transcribe_folder
from tests.test_meetings import META, FakeModel, filled_track, tone


def pcm(samples):
    return (np.clip(samples, -1, 1) * 32767).astype("<i2")


class FakePipeline:
    """Answers every chunk with one word at its start, like WhisperPipeline.generate."""

    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def generate(self, samples, **options):
        if self.fail:
            raise RuntimeError("device lost")
        self.calls.append((len(samples), options))
        return SimpleNamespace(words=[SimpleNamespace(word=" hello", start_ts=0.25, end_ts=0.5),
                                      SimpleNamespace(word=" ", start_ts=0.5, end_ts=0.5)])


def recognizer(pipeline=None, language="en"):
    pipeline = pipeline or FakePipeline()
    return WhisperRecognizer("unused", device="CPU", language=language,
                             pipeline_factory=lambda device: pipeline), pipeline


def test_recognizer_offsets_word_times_and_asks_for_the_language():
    rec, pipeline = recognizer()
    words = rec.words(np.zeros(RATE, dtype=np.float32), offset=60.0)
    assert [(w.text, w.time) for w in words] == [("hello", 60.25)]
    assert pipeline.calls[0][1] == {"task": "transcribe", "word_timestamps": True, "language": "<|en|>"}


def test_recognizer_leaves_the_language_to_whisper_on_auto():
    rec, pipeline = recognizer(language="auto")
    rec.words(np.zeros(RATE, dtype=np.float32), 0)
    assert "language" not in pipeline.calls[0][1]


def test_recognizer_falls_back_to_the_cpu():
    tried = []

    def factory(device):
        tried.append(device)
        if device == "GPU":
            raise RuntimeError("no GPU")
        return FakePipeline()
    rec = WhisperRecognizer("unused", device="GPU", pipeline_factory=factory, log=lambda m: None)
    assert tried == ["GPU", "CPU"] and rec.device == "CPU"


def test_a_chunk_ends_at_the_quietest_moment_near_its_length():
    audio = tone(130)
    audio[int(55.3 * RATE):int(55.6 * RATE)] = 0  # A pause 4.7 s before the 60 s mark
    track = ArrayTrack(pcm(audio))
    end = chunk_end(track, 0, RATE)
    assert 55.3 * RATE <= end <= 55.6 * RATE
    assert chunk_end(track, int(100 * RATE), RATE) == len(track)  # The last chunk runs to the end


def test_track_is_read_a_chunk_per_step(tmp_path):
    rec, pipeline = recognizer()
    transcriber = WhisperTrackTranscriber(filled_track(tmp_path, "mic.wav", 150), lambda: False, rec, SILENCE_RMS)
    steps = 1
    while not transcriber.step(final=True):
        steps += 1
    assert steps == 3 and len(pipeline.calls) == 3
    done, total = transcriber.done_and_total()
    assert done == total
    assert [w.time for w in transcriber.words] == sorted(w.time for w in transcriber.words)


def test_silent_chunks_are_never_sent_to_whisper(tmp_path):
    rec, pipeline = recognizer()
    track = ArrayTrack(np.zeros(90 * RATE, dtype="<i2"))
    transcriber = WhisperTrackTranscriber(track, lambda: False, rec, SILENCE_RMS)
    while not transcriber.step(final=True):
        pass
    assert pipeline.calls == [] and transcriber.words == []


def test_words_on_silence_are_dropped(tmp_path):
    # Sound only in the last seconds: the word Whisper places at 0.25 s has no sound near it.
    audio = np.zeros(20 * RATE, dtype=np.float32)
    audio[15 * RATE:] = tone(5)
    rec, _ = recognizer()
    transcriber = WhisperTrackTranscriber(ArrayTrack(pcm(audio)), lambda: False, rec, SILENCE_RMS)
    assert transcriber.step(final=True)
    assert transcriber.words == []


def test_whisper_waits_while_dictation_is_busy(tmp_path):
    rec, pipeline = recognizer()
    busy = [True]
    transcriber = WhisperTrackTranscriber(filled_track(tmp_path, "mic.wav", 10), lambda: busy[0], rec, SILENCE_RMS)
    assert not transcriber.step(final=True) and pipeline.calls == []
    busy[0] = False
    assert transcriber.step(final=True)


def test_empty_track_is_done_at_once():
    rec, pipeline = recognizer()
    transcriber = WhisperTrackTranscriber(ArrayTrack(np.zeros(0, dtype="<i2")), lambda: False, rec, SILENCE_RMS)
    assert transcriber.step(final=True) and pipeline.calls == []


def meeting_folder(tmp_path):
    folder = new_folder(tmp_path, datetime(2026, 11, 23, 9, 0))
    for name in ("mic.wav", "others.wav"):
        filled_track(folder, name, 3).close()
    meetings.write_meta(folder, {**META, "status": "interrupted"})
    return folder


def test_final_transcript_comes_from_whisper_when_it_is_installed(tmp_path):
    folder = meeting_folder(tmp_path)
    model, (rec, pipeline) = FakeModel(), recognizer()
    assert transcribe_folder(folder, lambda: model, lambda: False, log=lambda m: None, final_model=lambda: rec)
    mic, others, _ = meetings.read_words(folder)
    assert [w.text for w in mic] == ["hello"] and [w.text for w in others] == ["hello"]
    assert model.windows == 0  # The speech model wasn't needed
    assert rec._pipeline is None  # Released after the meeting


def test_speech_model_writes_the_transcript_without_whisper(tmp_path):
    folder = meeting_folder(tmp_path)
    model = FakeModel()
    assert transcribe_folder(folder, lambda: model, lambda: False, log=lambda m: None, final_model=lambda: None)
    mic, _, _ = meetings.read_words(folder)
    assert mic and mic[0].text.startswith("w")


def test_speech_model_takes_over_when_whisper_fails(tmp_path):
    folder = meeting_folder(tmp_path)
    model, (rec, _) = FakeModel(), recognizer(FakePipeline(fail=True))
    logged = []
    assert transcribe_folder(folder, lambda: model, lambda: False, log=logged.append, final_model=lambda: rec)
    mic, _, _ = meetings.read_words(folder)
    assert mic and mic[0].text.startswith("w")
    assert any("Whisper failed" in line for line in logged)


def test_a_loader_error_means_the_speech_model(tmp_path):
    folder = meeting_folder(tmp_path)
    model = FakeModel()

    def broken():
        raise OSError("model folder vanished")
    assert transcribe_folder(folder, lambda: model, lambda: False, log=lambda m: None, final_model=broken)
    assert meetings.read_words(folder)[0][0].text.startswith("w")


def test_nothing_loads_when_the_model_is_not_installed(monkeypatch):
    monkeypatch.setattr(meeting_whisper, "installed", lambda: False)
    assert meeting_whisper.load_installed() is None
