"""The final transcript of a meeting, written by Whisper Turbo.

Parakeet stays on dictation and on live text during a call: it is fast on short
clips. A meeting's final transcript has minutes to spare, and Whisper Turbo heard
calls and far-off voices in a room much better: about half the word errors on
phone recordings of in-person events, and a third fewer on a recorded call.

Whisper invents short phrases ("Thank you.") for silence, so silent stretches are
skipped and words with no sound near them are dropped, as for Parakeet.
"""
import numpy as np

from audio_chunks import BLOCK_SECONDS, TimedWord, drop_silent_words, sounding_blocks

MODEL_KEY = "turbo"        # MODEL_REGISTRY entry used for meeting transcripts
CHUNK_SECONDS = 60.0       # Audio per recognition step; a step yields to dictation between chunks
CUT_SEARCH_SECONDS = 10.0  # A chunk ends at the quietest 100 ms in its last stretch


def model_dir():
    from dictation_engine import MODEL_DIR, MODEL_REGISTRY
    return MODEL_DIR / MODEL_REGISTRY[MODEL_KEY]["local_dir"]


def installed():
    from model_store import installed as on_disk
    return on_disk(model_dir())


def load_installed(language="en", log=print):
    """A WhisperRecognizer when the meeting model is installed and loads, else None.
    None means meetings use the speech model, as before."""
    if not installed():
        return None
    try:
        return WhisperRecognizer(model_dir(), language=language, log=log)
    except Exception as error:
        log(f"Meeting: Whisper didn't load ({type(error).__name__}); using the speech model")
        return None


class WhisperRecognizer:
    """Whisper with word times on the GPU, or the CPU if the GPU refuses it."""

    def __init__(self, path, device="GPU", language="en", log=print, pipeline_factory=None):
        self._language = language if language and language != "auto" else None
        if pipeline_factory is None:
            import openvino_genai as genai
            from dictation_engine import CACHE_DIR
            from ov_devices import resolve_device
            device = resolve_device(device, log=log)
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            pipeline_factory = lambda device: genai.WhisperPipeline(
                str(path), device, word_timestamps=True, CACHE_DIR=str(CACHE_DIR))
        try:
            self._pipeline = pipeline_factory(device)
        except Exception as error:
            if device == "CPU":
                raise
            log(f"Meeting: Whisper failed on {device} ({type(error).__name__}); trying the CPU")
            device = "CPU"
            self._pipeline = pipeline_factory(device)
        self.device = device

    def words(self, samples, offset):
        """TimedWords for samples (16 kHz float), with times offset by offset seconds."""
        options = dict(task="transcribe", word_timestamps=True)
        if self._language:
            options["language"] = f"<|{self._language}|>"
        result = self._pipeline.generate(np.asarray(samples, dtype=np.float32), **options)
        found = []
        for word in result.words or []:
            text = word.word.strip()
            if text:
                found.append(TimedWord(text, round(offset + float(word.start_ts), 3)))
        return found

    def close(self):
        self._pipeline = None


def chunk_end(track, start, rate, length=CHUNK_SECONDS, search=CUT_SEARCH_SECONDS):
    """Where the chunk starting at start ends: the end of the track, or the middle of
    the quietest 100 ms block in the chunk's last search seconds."""
    end = start + int(length * rate)
    if end >= len(track):
        return len(track)
    lo = max(start + 1, end - int(search * rate))
    block = int(BLOCK_SECONDS * rate)
    stretch = np.asarray(track[lo:end], dtype=np.float32)
    usable = len(stretch) // block * block
    if usable < block:
        return end
    rms = np.sqrt(np.mean(np.square(stretch[:usable].reshape(-1, block)), axis=1))
    return lo + int(np.argmin(rms)) * block + block // 2


class WhisperTrackTranscriber:
    """One track, a chunk per step, in the shape of meetings.TrackTranscriber."""

    def __init__(self, track, busy, recognizer, silence, rate=16000):
        self.track, self._busy, self._recognizer = track, busy, recognizer
        self._silence, self._rate = silence, rate
        self._start = 0
        self._words = []
        self._complete = False

    def step(self, model=None, language=None, final=False):
        """Recognize the next chunk unless dictation is busy. True once the track is done.
        model and language are ignored: the recognizer was made for this meeting."""
        if self._complete:
            return True
        if self._busy():
            return False
        start = self._start
        end = chunk_end(self.track, start, self._rate)
        if end > start:
            samples = np.asarray(self.track[start:end], dtype=np.float32)  # Tracks read as float
            if sounding_blocks(samples, self._rate, self._silence).any():
                offset = start / self._rate
                found = self._recognizer.words(samples, offset)
                self._words += drop_silent_words(found, samples, offset, self._rate, self._silence)
        self._start = end
        self._complete = end >= len(self.track)
        return self._complete

    @property
    def words(self):
        return list(self._words)

    def done_and_total(self):
        total = len(self.track)
        return (total if self._complete else min(total, self._start)), total
