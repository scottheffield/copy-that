"""Compare Parakeet-family speech models on the same audio, offline, on the GPU.

takes:   run saved dictation takes (audio.wav) through every model, alternating which
         model goes first, and report time per take and where the words differ. With
         --judge, a Whisper model transcribes the takes where the models disagree, and
         each model's distance from it is reported (a tie-breaker, not ground truth).
meeting: run one or two meeting tracks through every model with the meeting settings
         (silence gate, dither, gap fill), and write <out>/<name>/words.json and
         speakers.json in the shape the benchmark compare scripts read.

Each model is name=folder, where the folder holds encoder-model.onnx,
decoder_joint-model.onnx, nemo128.onnx and vocab.txt.

Reports hold personal dictation or other people's speech: write them outside the
repository.
"""
import argparse
import json
import re
import statistics
import sys
import time
import wave
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dictation_engine import ParakeetModel, WhisperModel  # noqa: E402


def read_wav(path):
    with wave.open(str(path)) as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (16000, 1, 2):
            raise ValueError(f"{path}: expected 16 kHz mono 16-bit")
        return np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768


def norm(text):
    return re.sub(r"[^\w\s']", " ", text.lower()).split()


def edits(ref, hyp):
    """Word edit distance between two word lists."""
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        cur = [i]
        for j, h in enumerate(hyp, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (r != h)))
        prev = cur
    return prev[-1]


def word_diff(old, new, keep=5):
    a, b = old.split(), new.split()
    out = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            same = a[i1:i2]
            out.extend(same if len(same) <= keep * 2 else same[:keep] + ["…"] + same[-keep:])
            continue
        if i1 < i2:
            out.append("[-" + " ".join(a[i1:i2]) + "-]")
        if j1 < j2:
            out.append("{+" + " ".join(b[j1:j2]) + "+}")
    return " ".join(out)


def load_models(specs):
    models = []
    for spec in specs:
        name, folder = spec.split("=", 1)
        start = time.time()
        model = ParakeetModel(Path(folder), device="GPU", decoder_device="GPU")
        print(f"{name}: loaded in {time.time() - start:.1f}s on {model.device}+{model.decoder_device}",
              flush=True)
        models.append((name, model))
    return models


def run_takes(args):
    models = load_models(args.model)
    names = [name for name, _ in models]
    takes = []
    for path in Path(args.takes).expanduser().glob("*/take.json"):
        if (path.parent / "audio.wav").exists():
            takes.append(json.loads(path.read_text(encoding="utf-8")) | {"folder": path.parent})
    takes.sort(key=lambda take: take.get("timestamp", ""))
    if args.limit:
        takes = takes[-args.limit:]
    print(f"{len(takes)} takes, {sum(t.get('duration', 0) for t in takes) / 60:.1f} min of audio", flush=True)

    # Warm both pipelines so the first takes are not timed cold.
    warm = read_wav(takes[0]["folder"] / "audio.wav")
    for _, model in models:
        for _ in range(3):
            model.transcribe(warm)

    rows = []
    for index, take in enumerate(takes):
        audio = read_wav(take["folder"] / "audio.wav")
        # Keep the audio: the app prunes its take log while this runs.
        row = {"id": take["id"], "duration": len(audio) / 16000, "app_raw": take.get("raw", ""), "audio": audio}
        order = models if index % 2 == 0 else models[::-1]
        for name, model in order:
            start = time.perf_counter()
            row[name] = model.transcribe(audio)
            row[name + "_seconds"] = time.perf_counter() - start
        rows.append(row)
        if (index + 1) % 25 == 0:
            print(f"  {index + 1}/{len(takes)}", flush=True)

    base = names[0]
    report = [f"# Speech model comparison on {len(rows)} takes\n"]
    for name in names:
        seconds = [row[name + "_seconds"] for row in rows]
        long_ = [row[name + "_seconds"] for row in rows if row["duration"] >= 15]
        report.append(f"- **{name}** time per take: median {statistics.median(seconds):.3f}s, "
                      f"mean {statistics.mean(seconds):.3f}s, takes of 15s+ mean "
                      f"{statistics.mean(long_) if long_ else 0:.3f}s ({len(long_)} takes)")
    for name in names[1:]:
        differ = [row for row in rows if norm(row[name]) != norm(row[base])]
        words = sum(len(norm(row[base])) for row in rows)
        changed = sum(edits(norm(row[base]), norm(row[name])) for row in rows)
        report.append(f"- **{name} vs {base}**: {len(differ)} of {len(rows)} takes differ in words; "
                      f"{changed} word edits over {words} words ({changed / max(1, words):.1%})")

    if args.judge:
        judge = WhisperModel(Path(args.judge), device="GPU")
        differ = [row for row in rows if len({tuple(norm(row[n])) for n in names}) > 1]
        print(f"judging {len(differ)} takes with Whisper", flush=True)
        totals = {name: 0 for name in names}
        judged_words = 0
        for row in differ:
            row["judge"] = judge.transcribe(row["audio"])
            ref = norm(row["judge"])
            judged_words += len(ref)
            for name in names:
                row[name + "_vs_judge"] = edits(ref, norm(row[name]))
                totals[name] += row[name + "_vs_judge"]
        report.append(f"\n## Whisper Turbo as tie-breaker, on the {len(differ)} takes that differ "
                      f"({judged_words} Whisper words)\n")
        for name in names:
            report.append(f"- {name}: {totals[name]} word edits from Whisper "
                          f"({totals[name] / max(1, judged_words):.1%})")
        for name in names:
            closer = sum(1 for row in differ
                         if all(row[name + "_vs_judge"] < row[n + "_vs_judge"] for n in names if n != name))
            report.append(f"- {name} strictly closest to Whisper on {closer} takes")

    report.append("\n## Takes that differ\n")
    for row in rows:
        if len({tuple(norm(row[n])) for n in names}) == 1:
            continue
        report.append(f"### {row['id']} ({row['duration']:.1f}s)")
        for name in names[1:]:
            report.append(f"- {base} → {name}: {word_diff(row[base], row[name])}")
        if "judge" in row:
            report.append(f"- Whisper: {row['judge']}")
        report.append("")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for row in rows:
        row.pop("audio", None)
    (out / "takes.md").write_text("\n".join(report), encoding="utf-8")
    (out / "takes.json").write_text(json.dumps(rows, default=str, indent=1), encoding="utf-8")
    print("\n".join(report[:12]))


def run_meeting(args):
    from meetings import TrackTranscriber, open_track
    models = load_models(args.model)
    tracks = [("mic", args.mic)] + ([("others", args.others)] if args.others else [])
    for name, model in models:
        words = {}
        start = time.time()
        for track_name, path in tracks:
            track = open_track(Path(path))
            try:
                job = TrackTranscriber(track, busy=lambda: False)
                if not job.step(model, "en", final=True):
                    raise RuntimeError(f"{name}: {track_name} did not finish")
                words[track_name] = [[round(word.time, 2), word.text] for word in job.words]
            finally:
                track.close()
        words.setdefault("others", [])
        words["others_heard"] = bool(words["others"])
        folder = Path(args.out) / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "words.json").write_text(json.dumps(words), encoding="utf-8")
        (folder / "speakers.json").write_text(json.dumps({"labels": {}}), encoding="utf-8")
        print(f"{name}: {time.time() - start:.1f}s, "
              + ", ".join(f"{k} {len(v)} words" for k, v in words.items() if isinstance(v, list)), flush=True)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", action="append", required=True, help="name=folder; the first is the baseline")
    sub = parser.add_subparsers(dest="mode", required=True)
    takes = sub.add_parser("takes")
    takes.add_argument("takes", help="take log folder")
    takes.add_argument("--out", required=True)
    takes.add_argument("--limit", type=int)
    takes.add_argument("--judge", help="Whisper OpenVINO model folder")
    meeting = sub.add_parser("meeting")
    meeting.add_argument("mic")
    meeting.add_argument("--others")
    meeting.add_argument("--out", required=True)
    args = parser.parse_args()
    run_takes(args) if args.mode == "takes" else run_meeting(args)


if __name__ == "__main__":
    main()
