import threading
import time

import numpy as np

from audio_chunks import TimedWord, WindowedTranscript, window_ranges
from live_transcript import LiveTranscript

SR = 16000


def speechlike(seconds, seed=0):
    """Loud audio with short quiet gaps, so window cuts move to pauses."""
    rng = np.random.default_rng(seed)
    audio = rng.uniform(-0.2, 0.2, int(seconds * SR)).astype(np.float32)
    for gap in range(3, int(seconds), 4):
        audio[gap * SR:gap * SR + SR // 4] = 0
    return audio


def fake_window(calls):
    """One word per 0.5s of audio, named by its absolute position."""
    def transcribe(samples, offset):
        calls.append((round(offset, 3), len(samples)))
        count = int(len(samples) / SR / 0.5)
        return [TimedWord(f"w{round(offset + i * 0.5, 2)}", offset + i * 0.5) for i in range(count)]
    return transcribe


def test_growing_recording_matches_whole_recording_for_any_arrival_pattern():
    audio = speechlike(70)
    batch = WindowedTranscript(fake_window([]))
    batch.advance(audio, final=True)
    for step in (0.3, 1.0, 4.7):
        calls = []
        live = WindowedTranscript(fake_window(calls))
        seen = 0
        while seen < len(audio):
            seen = min(len(audio), seen + int(step * SR))
            live.advance(audio[:seen])
        before_release = len(calls)
        live.advance(audio, final=True)
        assert live.text == batch.text
        # Only the window that was still open at release is left.
        assert len(calls) - before_release == 1
        assert before_release == len(list(window_ranges(audio))) - 1


def test_preview_commits_nothing():
    audio = speechlike(20)
    calls = []
    live = WindowedTranscript(fake_window(calls))
    live.advance(audio[:18 * SR])
    committed = list(live.words)
    preview = live.preview(audio[:18 * SR])
    assert live.words == committed
    assert len(preview) > len(committed)


class FakeModel:
    def __init__(self, delay=0.0):
        self.infer_lock = threading.Lock()
        self.delay = delay
        self.calls = []

    def windowed_transcript(self, sample_rate, language, cancelled=None):
        inner = fake_window(self.calls)
        def window(samples, offset):
            deadline = time.monotonic() + self.delay
            while time.monotonic() < deadline:
                if cancelled and cancelled():
                    from audio_chunks import Cancelled
                    raise Cancelled()
                time.sleep(0.005)
            return inner(samples, offset)
        return WindowedTranscript(window, sample_rate)


def test_live_session_recognizes_finished_windows_and_matches_batch():
    audio = speechlike(40)
    recorded = {"n": 0}
    texts = []
    model = FakeModel()
    live = LiveTranscript(model, lambda: audio[:recorded["n"]], SR, "en", texts.append, interval=0.01)
    for n in range(0, len(audio) + 1, SR):
        recorded["n"] = n
        time.sleep(0.03)
    text = live.finish(audio)
    batch = WindowedTranscript(fake_window([]))
    batch.advance(audio, final=True)
    assert text == batch.text
    assert live.windows_while_recording == len(list(window_ranges(audio))) - 1
    assert texts and texts[-1].startswith("w0")


def test_release_preempts_a_slow_live_pass():
    audio = speechlike(10)
    model = FakeModel(delay=5)
    live = LiveTranscript(model, lambda: audio, SR, "en", None, interval=0.01)
    time.sleep(0.1)  # A provisional pass is now running.
    model.delay = 0
    start = time.monotonic()
    live.finish(audio)
    assert time.monotonic() - start < 0.5


def test_live_session_skips_while_an_earlier_take_holds_the_model():
    audio = speechlike(30)
    model = FakeModel()
    model.infer_lock.acquire()
    live = LiveTranscript(model, lambda: audio, SR, "en", None, interval=0.01)
    time.sleep(0.1)
    assert model.calls == []
    model.infer_lock.release()
    assert live.finish(audio)


def loud(seconds, seed=0):
    return np.random.default_rng(seed).uniform(-0.2, 0.2, int(seconds * SR)).astype(np.float32)


def test_a_loud_window_that_returns_nothing_is_split_until_it_speaks():
    """A burst inside a long window can make the model return nothing for all of it."""
    calls = []

    def transcribe(samples, offset):
        calls.append(len(samples) / SR)
        if len(samples) > 8 * SR:
            return []
        return [TimedWord(f"kept{i}", offset + 0.3 + i * 0.3) for i in range(6)]

    meeting = WindowedTranscript(transcribe)
    meeting.silence = 0.003
    meeting.fill_gaps = True
    meeting.advance(loud(20), final=True)
    assert any(word.text == "kept0" for word in meeting.words)
    assert calls[0] > 8 and any(length <= 8 for length in calls[1:])


def test_a_short_hole_keeps_a_phrase_and_drops_a_blurt():
    def texts(phrase):
        def transcribe(samples, offset):
            if len(samples) > 8 * SR:
                return [TimedWord("edge", offset + t) for t in (0.2, 5.0, 10.0)]
            return [TimedWord(word, offset + 0.2 + i * 0.3) for i, word in enumerate(phrase)]

        meeting = WindowedTranscript(transcribe)
        meeting.silence = 0.003
        meeting.fill_gaps = True
        meeting.advance(loud(14), final=True)
        return [word.text for word in meeting.words]

    assert "customers" in texts("our customers were effectively asking for this".split())
    assert "oh" not in texts(["oh", "see"])


def test_fill_gaps_does_not_redecode_a_window_that_already_has_words():
    calls = []
    meeting = WindowedTranscript(fake_window(calls))
    meeting.silence = 0.003
    meeting.fill_gaps = True
    meeting.advance(loud(10), final=True)
    assert len(calls) == 1


def test_silence_skips_silent_windows_and_drops_words_on_silence():
    """A listener's mic is silent for long stretches; the model invents words there."""
    audio = np.concatenate([speechlike(10, seed=1), np.zeros(40 * SR, dtype=np.float32), speechlike(10, seed=2)])
    calls = []
    gated = WindowedTranscript(fake_window(calls))
    gated.silence = 0.003
    gated.advance(audio, final=True)
    plain = WindowedTranscript(fake_window([]))
    plain.advance(audio, final=True)
    # Windows wholly inside the silence are never sent to the model.
    windows = list(window_ranges(audio))
    silent = [(s, e) for s, e in windows if s >= 10 * SR and e <= 50 * SR]  # Wholly inside the silence
    assert silent and len(calls) == len(windows) - len(silent)
    # No word is left on the silence, and every word on sound is kept.
    assert not [w for w in gated.words if 11.0 < w.time < 49.0]
    near_sound = [w.text for w in plain.words if w.time < 10.5 or w.time > 50.0]
    assert [w.text for w in gated.words if w.time < 10.5 or w.time > 50.0] == near_sound


def test_drop_silent_words_keeps_words_whose_time_runs_ahead_of_the_sound():
    from audio_chunks import drop_silent_words
    audio = np.zeros(6 * SR, dtype=np.float32)
    audio[3 * SR:3 * SR + SR // 2] = 0.1  # Sound from 3.0 to 3.5 s
    words = [TimedWord("early", 2.2), TimedWord("on", 3.2), TimedWord("late", 3.9), TimedWord("ghost", 0.8),
             TimedWord("after", 5.5)]
    kept = [w.text for w in drop_silent_words(words, audio, 0.0, SR, 0.003)]
    assert kept == ["early", "on", "late"]


def test_dither_reaches_the_model_but_not_the_silence_gate():
    """A speakerphone mic drops to exact zeros; the model hears faint noise instead."""
    audio = np.concatenate([speechlike(10, seed=1), np.zeros(40 * SR, dtype=np.float32)])
    heard = []

    def window(samples, offset):
        heard.append(np.array(samples))
        return fake_window([])(samples, offset)

    t = WindowedTranscript(window)
    t.silence, t.dither = 0.003, 0.0003
    t.advance(audio, final=True)
    plain = WindowedTranscript(fake_window([]))
    plain.silence = 0.003
    plain.advance(audio, final=True)
    # The same windows are skipped as silent, so the gate still judges the real audio.
    assert len(heard) == len([s for s, e in window_ranges(audio) if s < 10 * SR])
    assert [w.text for w in t.words] == [w.text for w in plain.words]
    # What the model heard has no exact zeros, and the noise is faint.
    first = heard[0]
    assert np.count_nonzero(first == 0) == 0
    assert float(np.sqrt(np.mean(np.square(first[-SR:])))) < 0.001  # Its last second is silence plus noise


def test_dither_is_the_same_in_a_preview_and_when_final():
    audio = speechlike(20)
    heard = []

    def window(samples, offset):
        heard.append((offset, np.array(samples)))
        return []

    t = WindowedTranscript(window)
    t.dither = 0.0003
    t.preview(audio)
    t.advance(audio, final=True)
    first = [a for off, a in heard if off == 0.0]
    assert len(first) >= 2 and all(np.array_equal(first[0][:len(a)], a[:len(first[0])]) for a in first)


def test_without_dither_the_model_hears_the_audio_unchanged():
    audio = speechlike(5)
    heard = []
    t = WindowedTranscript(lambda samples, offset: heard.append(samples) or [])
    t.advance(audio, final=True)
    assert np.array_equal(heard[0], audio)


def test_without_silence_every_window_is_recognized():
    audio = np.zeros(30 * SR, dtype=np.float32)
    calls = []
    plain = WindowedTranscript(fake_window(calls))
    plain.advance(audio, final=True)
    assert len(calls) == len(list(window_ranges(audio)))  # Dictation keeps its own gate
