"""Bounded Parakeet windows and conservative overlap stitching."""
import re
import numpy as np
from dataclasses import dataclass
from difflib import SequenceMatcher


class Cancelled(Exception):
    """A provisional recognition pass was abandoned."""


@dataclass(frozen=True)
class TimedWord:
    text: str
    time: float


def _window_end(audio, start, sample_rate, length):
    """End of the window at start. Reads no audio past start + length, so a
    window that ends before the recording does is final while still recording."""
    end = min(start + length, len(audio))
    if end < len(audio):
        frame = int(0.2 * sample_rate)
        candidates = range(max(start + length // 2, end - 2 * sample_rate), end - frame + 1, frame)
        quiet = [(float(np.sqrt(np.mean(np.square(audio[pos:pos + frame])))), pos + frame // 2)
                 for pos in candidates]
        if quiet:
            energy, boundary = min(quiet)
            if energy < 0.003:
                end = boundary
    return end


BLOCK_SECONDS = 0.1   # Silence is judged in 100 ms blocks
WORD_REACH = (0.5, 1.0)  # Seconds before and after a word's time that its sound may fall in: generous,
                         # since emission times can run a second ahead of the sound


def sounding_blocks(samples, sample_rate, threshold):
    """For each 100 ms block of samples, whether its level reaches threshold (RMS)."""
    block = int(BLOCK_SECONDS * sample_rate)
    usable = len(samples) // block * block
    if not usable:
        return np.zeros(0, dtype=bool)
    rms = np.sqrt(np.mean(np.square(np.asarray(samples[:usable], dtype=np.float32).reshape(-1, block)), axis=1))
    return rms >= threshold


def loud_gaps(words, samples, offset, sample_rate, threshold, min_gap=4.0, reach=WORD_REACH):
    """Loud stretches with no word nearby, as (start, end) in seconds.

    A speech model can return nothing for a whole window when a loud burst sits
    in it, while the same audio in a shorter slice transcribes. Callers re-decode
    these stretches. reach is how far around a word still counts as covered."""
    loud = sounding_blocks(samples, sample_rate, threshold)
    if not len(loud):
        return []
    before, after = reach
    covered = np.zeros(len(loud), dtype=bool)
    for word in words:
        first = int((word.time - offset - before) / BLOCK_SECONDS)
        last = int((word.time - offset + after) / BLOCK_SECONDS)
        covered[max(0, first):min(len(loud), max(0, last) + 1)] = True
    gaps, i, n = [], 0, len(loud)
    while i < n:
        if loud[i] and not covered[i]:
            j = i + 1
            while j < n and loud[j] and not covered[j]:
                j += 1
            if (j - i) * BLOCK_SECONDS >= min_gap:
                gaps.append((offset + i * BLOCK_SECONDS, offset + j * BLOCK_SECONDS))
            i = j
        else:
            i += 1
    return gaps


def _word_key(word):
    return re.sub(r"[^\w']", "", word.text.casefold())


def drop_echoed_prefix(existing, new, step=2.0, slack=1.0, min_run=4):
    """Drop the start of a later slice when it repeats the phrase just heard.

    Overlapping slices hear the shared audio twice and often time the second
    copy about one step later. A repeated phrase with other words in between,
    such as a saying, is not a prefix of the new slice and stays."""
    if not existing or not new:
        return list(new)
    limit = min(len(existing), len(new), 16)
    for size in range(limit, min_run - 1, -1):
        pairs = list(zip(existing[-size:], new[:size]))
        if any(_word_key(a) != _word_key(b) for a, b in pairs):
            continue
        deltas = [b.time - a.time for a, b in pairs]
        if max(deltas) - min(deltas) > 0.8:
            continue
        if all(step - slack <= delta <= step + slack for delta in deltas):
            return list(new[size:])
    return list(new)


def collapse_adjacent_echo(words, step=2.0, slack=1.0, min_run=4):
    """Drop a phrase repeated immediately, when the copy is about one slice step later.

    A saying that repeats a few words with other words between them does not match,
    so both copies stay."""
    kept = list(words)
    changed = True
    while changed:
        changed = False
        keys = [_word_key(word) for word in kept]
        for size in range(min(12, len(kept) // 2), min_run - 1, -1):
            for i in range(len(kept) - 2 * size + 1):
                if keys[i:i + size] != keys[i + size:i + 2 * size]:
                    continue
                deltas = [kept[i + size + k].time - kept[i + k].time for k in range(size)]
                if max(deltas) - min(deltas) > 0.8:
                    continue
                if all(step - slack <= delta <= step + slack for delta in deltas):
                    del kept[i + size:i + 2 * size]
                    changed = True
                    break
            if changed:
                break
    return kept


def keep_one_hearing(existing, new, near=0.25):
    """Where two slices timed the same moment, keep the hearing with more words.

    Different words at the same time are two transcripts of one stretch, not two
    things that were said. The phrase runs on from the clash until the words
    space out. Words outside that moment stay from both."""
    if not existing or not new:
        return merge_words(existing, new)
    clashing = [i for i, word in enumerate(new)
                if any(abs(word.time - other.time) <= near for other in existing)]
    if not clashing:
        return merge_words(existing, new)
    start = end = clashing[0]
    while end + 1 < len(new) and new[end + 1].time - new[end].time <= 0.6:
        end += 1
    phrase = new[start:end + 1]
    first, last = phrase[0].time - near, phrase[-1].time
    covered = [word for word in existing if first <= word.time <= last]
    if len(phrase) > len(covered):
        drop = {(word.time, word.text) for word in covered}
        kept = [word for word in existing if (word.time, word.text) not in drop]
        return merge_words(kept, new)
    drop = {(word.time, word.text) for word in phrase}
    kept = [word for word in new if (word.time, word.text) not in drop]
    return merge_words(existing, kept)


def merge_words(*groups):
    """Words from several passes, in time order, without a repeated word at the same moment."""
    words = sorted((word for group in groups for word in group), key=lambda word: word.time)
    kept = []
    for word in words:
        key = _word_key(word)
        if kept and abs(word.time - kept[-1].time) <= 0.3 and key == _word_key(kept[-1]):
            continue
        kept.append(word)
    return kept


def drop_silent_words(words, samples, offset, sample_rate, threshold):
    """words without the ones that have no sound near them. A speech model asked about
    silence can still answer, often with a short phrase in another language; those words
    sit on audio below threshold."""
    loud = sounding_blocks(samples, sample_rate, threshold)
    if not len(loud):
        return list(words)
    before, after = WORD_REACH
    kept = []
    for word in words:
        first = int((word.time - offset - before) / BLOCK_SECONDS)
        last = int((word.time - offset + after) / BLOCK_SECONDS)
        if loud[max(0, first):max(0, last) + 1].any():
            kept.append(word)
    return kept


def _window_sizes(sample_rate, maximum, overlap):
    length, shared = int(maximum * sample_rate), int(overlap * sample_rate)
    if length <= shared or shared < 0:
        raise ValueError("Window length must exceed overlap")
    return length, shared


def window_ranges(audio, sample_rate=16000, maximum=14.5, overlap=2.5):
    length, shared = _window_sizes(sample_rate, maximum, overlap)
    start = 0
    while start < len(audio):
        end = _window_end(audio, start, sample_rate, length)
        yield start, end
        if end == len(audio):
            break
        start = max(start + 1, end - shared)


class WindowedTranscript:
    """Transcribe a growing recording window by window.

    Windows that end before the recording so far are final, so they can be
    recognized while the user is still talking; the result after the last
    window equals recognizing the whole recording at once.

    transcribe(samples, offset_seconds) returns TimedWords with absolute times.

    silence: an RMS level, or None. When set, a window with no 100 ms block at that level
    is not recognized at all, and words with no sound near them are dropped. Meetings
    set it: a listener's mic is silent for much of a call, and the model invents words
    for silence.

    dither: an RMS level, or None. When set, the model hears each window with that much
    faint noise added; silence is still judged on the real audio. A speakerphone mic
    drops to exact zeros between phrases, and Parakeet given speech amid exact zeros
    can return nothing for whole phrases.
    """

    def __init__(self, transcribe, sample_rate=16000, maximum=14.5, overlap=2.5):
        self._transcribe, self.sample_rate = transcribe, sample_rate
        self._length, self._shared = _window_sizes(sample_rate, maximum, overlap)
        self.words = []
        self._start = 0
        self._previous_end = None
        self.complete = False
        self.silence = None
        self.dither = None
        self._after_silence = False  # The last window was skipped, so there is no overlap to stitch
        # Re-decode loud stretches the window left blank. A long clip that contains a
        # burst often returns nothing, while the same audio in a shorter slice does not.
        self.fill_gaps = False

    def _heard(self, samples, start):
        """samples as the model hears them: with the dither, seeded by position, so a
        window gets the same noise in a preview and when it is final."""
        if not self.dither:
            return samples
        noise = np.random.default_rng(start).normal(0, self.dither, len(samples))
        return (np.asarray(samples, dtype=np.float32) + noise).astype(np.float32)

    def _recognize(self, samples, start):
        offset = start / self.sample_rate
        if self.silence is None:
            return self._transcribe(self._heard(samples, start), offset), False
        if not sounding_blocks(samples, self.sample_rate, self.silence).any():
            return [], True
        words = self._transcribe(self._heard(samples, start), offset)
        return drop_silent_words(words, samples, offset, self.sample_rate, self.silence), False

    def _join(self, words, start):
        if self._previous_end is None:
            return list(words)
        if self._after_silence:
            return self.words + list(words)
        return stitch_overlap(self.words, words, start / self.sample_rate,
                              self._previous_end / self.sample_rate)

    def advance(self, audio, final=False):
        """Recognize every window that is final for this audio. Returns the count."""
        added = 0
        while not self.complete and self._start < len(audio):
            if not final and self._start + self._length >= len(audio):
                break  # This window can still grow or move its cut.
            start = self._start
            end = _window_end(audio, start, self.sample_rate, self._length)
            words, silent = self._recognize(audio[start:end], start)
            if not silent and self.fill_gaps and self.silence is not None:
                words = self._fill_gaps(audio, start, end, words)
            if not silent:
                self.words = self._join(words, start)
                if self.fill_gaps:
                    self.words = collapse_adjacent_echo(self.words)
            self._previous_end, self._after_silence = end, silent
            added += 1
            if end == len(audio):
                self.complete = True
            else:
                self._start = max(start + 1, end - self._shared)
        if final:
            self.complete = True
        return added

    @property
    def position(self):
        """Samples recognized so far (the start of the next window)."""
        return self._start

    def _fill_gaps(self, audio, start, end, words):
        """Recognize loud stretches this window left blank, splitting until a slice speaks.

        A short hole has to come back as a phrase. One or two words there are usually
        the model guessing at room noise, and they stay out."""
        gaps = loud_gaps(words, audio[start:end], start / self.sample_rate,
                         self.sample_rate, self.silence, min_gap=2.0, reach=(0.2, 0.3))
        for begin, finish in gaps:
            gs = max(start, int(round(begin * self.sample_rate)))
            ge = min(end, int(round(finish * self.sample_rate)))
            if ge - gs < int(2.0 * self.sample_rate):
                continue
            extra = self._decode_span(audio, gs, ge)
            if finish - begin >= 6 or len(extra) >= 6:
                words = keep_one_hearing(words, drop_echoed_prefix(words, extra))
        return words

    def _decode_span(self, audio, start, end):
        """A loud hole. Longer holes are read in overlapping 4-second slices.

        One cut through the middle can land in the sentence and both halves come
        back empty. A slice has to return a phrase; a couple of words is noise."""
        if end <= start:
            return []
        if end - start < int(6 * self.sample_rate):
            extra, silent = self._recognize(audio[start:end], start)
            return [] if silent else extra
        step, width = int(2 * self.sample_rate), int(4 * self.sample_rate)
        found, pos = [], start
        while pos < end:
            ge = min(end, pos + width)
            if ge - pos >= int(2 * self.sample_rate):
                extra, silent = self._recognize(audio[pos:ge], pos)
                if not silent and len(extra) >= 6:
                    found = keep_one_hearing(found, drop_echoed_prefix(found, extra))
            if ge == end:
                break
            pos += step
        return found

    def preview(self, audio):
        """Final windows plus a provisional pass over the open tail; commits nothing."""
        if self._start >= len(audio):
            return list(self.words)
        tail, silent = self._recognize(audio[self._start:], self._start)
        return list(self.words) if silent else self._join(tail, self._start)

    @property
    def text(self):
        return " ".join(word.text for word in self.words)


def windows(audio, sample_rate=16000, maximum=14.5, overlap=2.5):
    for start, end in window_ranges(audio, sample_rate, maximum, overlap):
        yield audio[start:end]


def stitch_timed(left, right, tolerance=1.0):
    """Remove matching boundary words only when their audio times also agree.

    Decoder emission times are approximate. Uncertain matches retain words;
    a later repetition outside the shared audio must never be removed.
    """
    normalize = lambda word: re.sub(r"[^\w']", "", word.text.casefold())
    for size in range(min(len(left), len(right), 16), 0, -1):
        pairs = list(zip(left[-size:], right[:size]))
        # Longer agreement can tolerate decoder delay near a cut. A lone word
        # needs close timing so a quick "no, no" repetition remains intact.
        allowed_delay = min(tolerance, size * 0.12)
        if all(normalize(a) == normalize(b) and abs(a.time - b.time) <= allowed_delay
               for a, b in pairs):
            return left + right[size:]
    return left + right


def stitch_overlap(left, right, overlap_start, overlap_end, edge=0.5):
    """Join two windows inside their shared audio so each word comes from one.

    Window edges are unreliable in both directions: a word clipped at a cut is
    misheard ("text box" became "Xbox"), and a window's first second can miss
    words it lacks context for. Prefer a junction at words both windows agree
    on, in text and time, nearest the overlap middle. Without agreement, trust
    the left window until shortly before its clipped end.
    """
    normalize = lambda word: re.sub(r"[^\w']", "", word.text.casefold())
    left_ids = [i for i, w in enumerate(left) if w.time >= overlap_start - 0.3]
    right_ids = [j for j, w in enumerate(right) if w.time <= overlap_end + 0.3]
    matcher = SequenceMatcher(None, [normalize(left[i]) for i in left_ids],
                              [normalize(right[j]) for j in right_ids], autojunk=False)
    middle = (overlap_start + overlap_end) / 2
    anchors = [(left_ids[a + k], right_ids[b + k])
               for a, b, size in matcher.get_matching_blocks() if size >= 2
               for k in range(size)
               if abs(left[left_ids[a + k]].time - right[right_ids[b + k]].time) <= 0.5]
    if anchors:
        i, j = min(anchors, key=lambda pair: abs(left[pair[0]].time - middle))
        # The right window heard what follows the anchor, so its punctuation wins.
        return left[:i] + right[j:]
    if right and right[0].time > overlap_start + 0.2:
        # The next pass began after the shared band (a sparse retry), so
        # keep the previous window's tail instead of clipping at overlap_end.
        return stitch_timed(left, right)
    kept = [word for word in left if word.time < overlap_end - edge]
    cutoff = kept[-1].time if kept else overlap_start
    # Emission times jitter by about one encoder frame between windows.
    tail = [word for word in right if word.time > cutoff + 0.04]
    return stitch_timed(kept, tail)


def stitch(left, right, max_words=6):
    # Only 0.75 seconds of audio is shared. A whole repeated sentence cannot
    # be overlap; prefer a duplicate word over deleting newly spoken content.
    if not left:
        return right.strip()
    if not right:
        return left.strip()
    a, b = left.split(), right.split()
    normalize = lambda word: re.sub(r"[^\w']", "", word.casefold())
    for size in range(min(max_words, len(a), len(b)), 0, -1):
        if [normalize(w) for w in a[-size:]] == [normalize(w) for w in b[:size]]:
            return " ".join(a + b[size:])
    return left.rstrip() + " " + right.lstrip()
