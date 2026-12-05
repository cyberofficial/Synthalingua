"""Offline two-speaker file processing with aligned audio and captions."""

import argparse
import math
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np
import soundfile as sf

SAMPLE_RATE = 16000
MODELS = ("tiny", "base", "small", "medium", "large-v2", "large-v3")


def local_model(model_dir, model):
    """Resolve a complete local FasterWhisper snapshot without hub access."""
    repo = Path(model_dir) / "FasterWhisper" / f"models--Systran--faster-whisper-{model}"
    ref = repo / "refs" / "main"
    if not ref.is_file():
        raise FileNotFoundError(f"Missing local model reference: {ref}")
    revision = ref.read_text(encoding="utf-8").strip()
    if not revision or any(c not in "0123456789abcdef" for c in revision.lower()):
        raise ValueError(f"Invalid local model reference: {ref}")
    snapshot = repo / "snapshots" / revision
    missing = [name for name in ("model.bin", "config.json", "tokenizer.json")
               if not (snapshot / name).is_file()]
    if missing:
        raise FileNotFoundError(f"Incomplete local model {snapshot}: missing {', '.join(missing)}")
    return snapshot


def normalize_segments(segments, samples):
    """Clip times to the audio and assign stable labels in first-arrival order."""
    valid = []
    for start, end, speaker in segments:
        if not math.isfinite(start) or not math.isfinite(end):
            continue
        a = max(0, min(samples, round(start * SAMPLE_RATE)))
        b = max(0, min(samples, round(end * SAMPLE_RATE)))
        if b > a:
            valid.append((a / SAMPLE_RATE, b / SAMPLE_RATE, str(speaker)))
    valid.sort(key=lambda item: item[0])
    labels = {}
    for _, _, speaker in valid:
        if speaker not in labels:
            labels[speaker] = f"Speaker {len(labels) + 1}"
    if not labels:
        raise ValueError("No valid speaker segments were detected.")
    if len(labels) > 2:
        raise ValueError(f"Detected {len(labels)} speakers; this pipeline supports at most two.")
    return valid, labels


def srt_time(seconds):
    ms = max(0, round(seconds * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def write_srt(path, cues):
    with Path(path).open("x", encoding="utf-8", newline="\n") as out:
        for index, (start, end, label, text) in enumerate(sorted(cues, key=lambda x: x[0]), 1):
            out.write(f"{index}\n{srt_time(start)} --> {srt_time(end)}\n{label}: {text.strip()}\n\n")


def activity_groups(segments, speaker, samples, gap=2.0, maximum=30.0):
    """Join nearby turns and split long activity into bounded sample ranges."""
    spans = sorted((max(0, round(start * SAMPLE_RATE)), min(samples, round(end * SAMPLE_RATE)))
                   for start, end, who in segments if who == speaker)
    merged = []
    for start, end in spans:
        if end <= start:
            continue
        if merged and start - merged[-1][1] <= gap * SAMPLE_RATE:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    size = round(maximum * SAMPLE_RATE)
    return [(pos, min(end, pos + size)) for start, end in merged for pos in range(start, end, size)]


def transcribe_tracks(tracks, labels, snapshot, device, language, activity=None):
    # The existing wrapper returns text only. Its underlying engine provides
    # timestamped segments and accepts a local snapshot directory directly.
    from modules.FasterWhisper import FasterWhisperModel

    model = FasterWhisperModel(str(snapshot), device=device, download_root=str(snapshot.parent),
                               compute_type="int8_float16" if device == "cuda" else "default").audio_model
    original, english = [], []
    for speaker, audio in tracks.items():
        print(f"Transcribing and translating {labels[speaker]}...", file=sys.stderr, flush=True)
        groups = activity_groups(activity, speaker, len(audio)) if activity is not None else [(0, len(audio))]
        for group_start, group_end in groups:
            group_language = language
            for task, result in (("transcribe", original), ("translate", english)):
                segments, info = model.transcribe(audio[group_start:group_end], language=group_language, task=task,
                                                  condition_on_previous_text=False, vad_filter=True)
                if task == "transcribe" and group_language is None:
                    group_language = getattr(info, "language", None)
                for segment in segments:
                    start = max(group_start / SAMPLE_RATE, group_start / SAMPLE_RATE + float(segment.start))
                    end = min(group_end / SAMPLE_RATE, group_start / SAMPLE_RATE + float(segment.end))
                    if end > start and segment.text.strip():
                        result.append((start, end, labels[speaker], segment.text))
    return original, english


def run(input_path, prefix, model_dir, nemo_exe=None, device="cpu", model="base", language=None):
    from modules.speaker_diarization import diarize
    from modules.speaker_separation import build_speaker_tracks

    input_path, prefix, model_dir = (Path(p).resolve() for p in (input_path, prefix, model_dir))
    nemo_exe = Path(nemo_exe).resolve() if nemo_exe is not None else None
    if not input_path.is_file():
        raise FileNotFoundError(f"Input file does not exist: {input_path}")
    snapshot = local_model(model_dir, model)
    normalized = prefix.with_name(prefix.name + "_normalized.wav")
    original_path = prefix.with_name(prefix.name + "_original.srt")
    english_path = prefix.with_name(prefix.name + "_english.srt")
    track_paths = [prefix.with_name(prefix.name + f"_speaker_{i}.wav") for i in (1, 2)]
    for path in (normalized, original_path, english_path, *track_paths):
        if path.exists():
            raise FileExistsError(f"Output already exists: {path}")
    if not prefix.parent.is_dir():
        raise FileNotFoundError(f"Output directory does not exist: {prefix.parent}")
    print("Normalizing audio...", file=sys.stderr, flush=True)
    try:
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-n", "-protocol_whitelist", "file,pipe", "-i", str(input_path),
                        "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le",
                        str(normalized)], check=True)
    except FileNotFoundError as exc:
        raise FileNotFoundError("FFmpeg was not found; add ffmpeg to PATH and retry.") from exc
    audio, rate = sf.read(normalized, dtype="float32")
    if rate != SAMPLE_RATE or audio.ndim != 1 or not len(audio):
        raise ValueError("Normalized audio must be nonempty mono 16 kHz audio.")
    print("Diarizing speakers...", file=sys.stderr, flush=True)
    segments, labels = normalize_segments(diarize(normalized, model_dir, nemo_exe=nemo_exe), len(audio))
    print("Separating speakers...", file=sys.stderr, flush=True)
    tracks = build_speaker_tracks(audio, segments, model_dir, device=device)
    if set(tracks) != set(labels):
        raise ValueError("Separator speaker IDs do not match diarization.")
    ordered = {speaker: np.asarray(tracks[speaker], dtype=np.float32) for speaker in labels}
    for speaker, track in ordered.items():
        if track.ndim != 1 or len(track) != len(audio) or not np.isfinite(track).all():
            raise ValueError(f"Invalid aligned audio for {labels[speaker]}.")
    for speaker, track in ordered.items():
        path = track_paths[int(labels[speaker].split()[-1]) - 1]
        with path.open("xb") as handle:
            sf.write(handle, track, SAMPLE_RATE, format="WAV", subtype="PCM_16")
    original, english = transcribe_tracks(ordered, labels, snapshot, device, language, segments)
    # Retain a cue only where the associated speaker has diarized activity.
    def restrict(cues):
        output = []
        for start, end, label, text in cues:
            intersections = [(max(start, a), min(end, b)) for a, b, speaker in segments
                             if labels[speaker] == label and min(end, b) > max(start, a)]
            if intersections:
                output.append((min(x[0] for x in intersections), max(x[1] for x in intersections), label, text))
        return output
    write_srt(original_path, restrict(original))
    write_srt(english_path, restrict(english))
    return [normalized, *(track_paths[int(labels[s].split()[-1]) - 1] for s in labels), original_path, english_path]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file_input", required=True, help="Local recorded audio or video")
    parser.add_argument("--file_output", required=True, help="Output path prefix in an existing directory; normalized WAV is retained")
    from modules.run_manager import models_dir
    parser.add_argument("--model_dir", type=Path, default=Path(models_dir()))
    parser.add_argument("--nemo_exe", type=Path)
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    parser.add_argument("--model", choices=MODELS, default="base")
    parser.add_argument("--language", help="Source language code; omit for detection")
    args = parser.parse_args(argv)
    if urlsplit(args.file_input).scheme.lower() in ("http", "https", "rtsp", "rtmp", "ftp"):
        parser.error("Only local recorded files are supported.")
    try:
        outputs = run(args.file_input, args.file_output, args.model_dir, args.nemo_exe,
                      args.device, args.model, args.language)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Speaker pipeline failed: {exc}", file=sys.stderr)
        return 1
    for path in outputs:
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
