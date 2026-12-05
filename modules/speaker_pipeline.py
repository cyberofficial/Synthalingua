"""Offline two-speaker file processing with aligned audio and captions."""

import argparse
import html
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


def write_vtt(path, cues):
    with Path(path).open("x", encoding="utf-8", newline="\n") as out:
        out.write("WEBVTT\n\n")
        for start, end, label, text in sorted(cues, key=lambda x: x[0]):
            out.write(f"{srt_time(start).replace(',', '.')} --> {srt_time(end).replace(',', '.')}\n")
            out.write(html.escape(f"{label}: {text.strip()}", quote=False) + "\n\n")


def ass_time(centiseconds):
    hours, remaining = divmod(centiseconds, 360000)
    minutes, remaining = divmod(remaining, 6000)
    seconds, hundredths = divmod(remaining, 100)
    return f"{hours}:{minutes:02}:{seconds:02}.{hundredths:02}"


def write_ass(path, cues):
    header = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 1920\nPlayResY: 1080\n\n"
              "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
              "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, "
              "Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
              "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,0,2,30,30,30,1\n\n"
              "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    with Path(path).open("x", encoding="utf-8", newline="\n") as out:
        out.write(header)
        for start, end, label, text in sorted(cues, key=lambda x: x[0]):
            start_cs = max(0, round(start * 100))
            end_cs = max(start_cs + 1, round(end * 100))
            safe_label = label.replace(",", " ").replace("\n", " ").replace("\r", " ")
            visible = f"{label}: {text.strip()}".replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")
            visible = visible.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\N")
            out.write(f"Dialogue: 0,{ass_time(start_cs)},{ass_time(end_cs)},Default,{safe_label},0,0,0,,{visible}\n")


def selected_formats(value):
    if value == "all":
        return ("srt", "ass", "vtt")
    if value not in ("srt", "ass", "vtt"):
        raise ValueError(f"Unsupported caption format: {value}")
    return (value,)


def unsupported_main_options(args):
    """List main-app options that this pipeline cannot apply safely."""
    unsupported = []
    if getattr(args, "demo", False):
        unsupported.append("--demo")
    makecaptions = getattr(args, "makecaptions", False)
    if isinstance(makecaptions, str):
        if makecaptions.lower() == "compare":
            unsupported.append("--makecaptions compare")
        else:
            unsupported.append(f"--makecaptions {makecaptions}")
    if getattr(args, "about", False):
        unsupported.append("--about")
    if getattr(args, "checkupdate", False):
        unsupported.append("--checkupdate")
    if getattr(args, "bugreport", False):
        unsupported.append("--bugreport")
    if getattr(args, "updatebranch", "master") != "master":
        unsupported.append("--updatebranch")
    if getattr(args, "subtype", None):
        unsupported.append(f"--subtype {args.subtype}")
    if getattr(args, "substyle", None):
        unsupported.append("--substyle")
    if getattr(args, "word_timestamps", False):
        unsupported.append("--word_timestamps")
    if getattr(args, "translate", False):
        unsupported.append("--translate")
    if getattr(args, "transcribe", False):
        unsupported.append("--transcribe")
    if getattr(args, "silent_detect", False):
        unsupported.append("--silent_detect")
    if getattr(args, "silent_threshold", -35.0) != -35.0:
        unsupported.append("--silent_threshold")
    if getattr(args, "silent_duration", 0.5) != 0.5:
        unsupported.append("--silent_duration")
    if getattr(args, "batchmode", 1) != 1:
        unsupported.append("--batchmode")
    if getattr(args, "adaptive_batch", False):
        unsupported.append("--adaptive_batch")
    if getattr(args, "cpu_batches", None) is not None:
        unsupported.append("--cpu_batches")
    if getattr(args, "batchjobsize", 4) != 4:
        unsupported.append("--batchjobsize")
    if getattr(args, "max_cpu_time", 300) != 300:
        unsupported.append("--max_cpu_time")
    if getattr(args, "stop_cpu_at", 0.95) != 0.95:
        unsupported.append("--stop_cpu_at")
    if getattr(args, "isolate_vocals", False):
        unsupported.append("--isolate_vocals")
    if getattr(args, "demucs_model", "htdemucs") != "htdemucs":
        unsupported.append("--demucs_model")
    if getattr(args, "model_source", "whisper") != "whisper":
        unsupported.append("--model_source")
    if getattr(args, "ram", "2gb") != "2gb":
        unsupported.append("--ram")
    if getattr(args, "ramforce", False):
        unsupported.append("--ramforce")
    if getattr(args, "fp16", False):
        unsupported.append("--fp16")
    if getattr(args, "compute_type", "default") != "default":
        unsupported.append("--compute_type")
    if getattr(args, "intelligent_mode", False):
        unsupported.append("--intelligent_mode")
    if getattr(args, "condition_on_previous_text", False):
        unsupported.append("--condition_on_previous_text")
    if getattr(args, "timeout", 0):
        unsupported.append("--timeout")
    if getattr(args, "keep_temp", False):
        unsupported.append("--keep_temp")
    if getattr(args, "save_transcript", False):
        unsupported.append("--save_transcript")
    if getattr(args, "save_folder", "out") != "out":
        unsupported.append("--save_folder")
    if getattr(args, "ignorelist", None):
        unsupported.append("--ignorelist")
    if getattr(args, "auto_blocklist", False):
        unsupported.append("--auto_blocklist")
    if getattr(args, "retry", False):
        unsupported.append("--retry")
    if getattr(args, "no_log", False):
        unsupported.append("--no_log")
    if getattr(args, "debug", False):
        unsupported.append("--debug")
    if getattr(args, "stream_translate", False):
        unsupported.append("--stream_translate")
    if getattr(args, "stream_transcribe", False):
        unsupported.append("--stream_transcribe")
    if getattr(args, "stream_original_text", False):
        unsupported.append("--stream_original_text")
    if getattr(args, "stream_language", None):
        unsupported.append("--stream_language")
    if getattr(args, "stream_chunks", 5) != 5:
        unsupported.append("--stream_chunks")
    if getattr(args, "paddedaudio", 0) != 0:
        unsupported.append("--paddedaudio")
    if getattr(args, "selectsource", None):
        unsupported.append("--selectsource")
    if getattr(args, "cookies", None) or getattr(args, "cookies_from_browser", None):
        unsupported.append("--cookies / --cookies-from-browser")
    if getattr(args, "remote_hls_password_id", None) or getattr(args, "remote_hls_password", None):
        unsupported.append("--remote_hls_password_id / --remote_hls_password")
    if getattr(args, "discord_webhook", None):
        unsupported.append("--discord_webhook")
    if getattr(args, "list_microphones", False):
        unsupported.append("--list_microphones")
    if getattr(args, "detect_sound", False):
        unsupported.append("--detect_sound")
    if getattr(args, "energy_threshold", 100) != 100:
        unsupported.append("--energy_threshold")
    if getattr(args, "mic_calibration_time", None) is not None:
        unsupported.append("--mic_calibration_time")
    if getattr(args, "record_timeout", 1) != 1:
        unsupported.append("--record_timeout")
    if getattr(args, "phrase_timeout", 1) != 1:
        unsupported.append("--phrase_timeout")
    if getattr(args, "mic_chunk_size", 1) != 1:
        unsupported.append("--mic_chunk_size")
    if getattr(args, "cuda_device", 0) != 0:
        unsupported.append("--cuda_device")
    if getattr(args, "fixsrt", None):
        unsupported.append("--fixsrt")
    if getattr(args, "preload", None) is not None:
        unsupported.append("--preload")
    if getattr(args, "serverip", "127.0.0.1") != "127.0.0.1":
        unsupported.append("--serverip")
    if getattr(args, "portnumber", None) is not None:
        unsupported.append("--portnumber")
    if getattr(args, "https", None) is not None:
        unsupported.append("--https")
    if getattr(args, "desktop", False):
        unsupported.append("--desktop")
    if getattr(args, "launchui", False):
        unsupported.append("--launchui")
    if getattr(args, "video_input", None):
        unsupported.append("--video_input")
    return unsupported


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


def validate_paths(input_path, prefix, formats=("srt",)):
    if urlsplit(str(input_path)).scheme.lower() in ("http", "https", "rtsp", "rtmp", "ftp"):
        raise ValueError("Only local recorded files are supported.")
    input_path, prefix = (Path(p).resolve() for p in (input_path, prefix))
    if not input_path.is_file():
        raise FileNotFoundError(f"Input file does not exist: {input_path}")
    normalized = prefix.with_name(prefix.name + "_normalized.wav")
    track_paths = [prefix.with_name(prefix.name + f"_speaker_{i}.wav") for i in (1, 2)]
    caption_paths = [prefix.with_name(prefix.name + f"_{kind}.{fmt}")
                     for fmt in formats for kind in ("original", "english")]
    for path in (normalized, *caption_paths, *track_paths):
        if path.exists():
            raise FileExistsError(f"Output already exists: {path}")
    if not prefix.parent.is_dir():
        raise FileNotFoundError(f"Output directory does not exist: {prefix.parent}")
    return input_path, prefix, normalized, track_paths


def run(input_path, prefix, model_dir, nemo_exe=None, device="cpu", model="base", language=None,
        caption_format="srt"):
    from modules.speaker_diarization import diarize
    from modules.speaker_separation import build_speaker_tracks

    formats = selected_formats(caption_format)
    input_path, prefix, normalized, track_paths = validate_paths(input_path, prefix, formats)
    model_dir = Path(model_dir).resolve()
    nemo_exe = Path(nemo_exe).resolve() if nemo_exe is not None else None
    snapshot = local_model(model_dir, model)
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
    original, english = restrict(original), restrict(english)
    writers = {"srt": write_srt, "ass": write_ass, "vtt": write_vtt}
    captions = []
    for fmt in formats:
        for kind, cues in (("original", original), ("english", english)):
            path = prefix.with_name(prefix.name + f"_{kind}.{fmt}")
            writers[fmt](path, cues)
            captions.append(path)
    return [normalized, *(track_paths[int(labels[s].split()[-1]) - 1] for s in labels), *captions]


def run_from_main(args):
    """Run speaker mode using the main application's file-output conventions."""
    from modules.run_manager import models_dir

    try:
        unsupported = unsupported_main_options(args)
        if unsupported:
            raise ValueError("--speaker_pipeline does not support: " + ", ".join(unsupported) + ".")
        if not args.file_input:
            raise ValueError("--speaker_pipeline requires --file_input for a local recorded file.")
        if args.stream or args.auto_hls or args.microphone_enabled or args.set_microphone:
            raise ValueError("--speaker_pipeline supports recorded files only, not live input.")
        if args.target_language and args.target_language.lower() not in ("en", "english"):
            raise ValueError("Speaker translation currently supports English only.")
        caption_format = args.caption_format or "srt"
        formats = selected_formats(caption_format)
        if args.print_srt_to_console and "srt" not in formats:
            raise ValueError("--print_srt_to_console requires srt or all caption format.")
        input_path = Path(args.file_input)
        name = args.file_output_name or input_path.stem
        if not name or name in (".", "..") or Path(name).name != name or "/" in name or "\\" in name:
            raise ValueError("--file_output_name must be a filename prefix, not a path.")
        directory = Path(args.file_output) if args.file_output else input_path.resolve().parent
        input_path, prefix, *_ = validate_paths(args.file_input, directory / name, formats)
        root = Path(models_dir(None if args.model_dir == "models" else args.model_dir)).resolve()
        device = args.device.lower()
        if device == "auto":
            import torch
            device = "cuda" if torch.cuda.is_available() else "cpu"
        if device not in ("cpu", "cuda"):
            raise ValueError("Speaker mode supports --device cpu, cuda, or auto.")
        language = args.language
        if language and len(language) > 3:
            from whisper.tokenizer import TO_LANGUAGE_CODE
            language = TO_LANGUAGE_CODE.get(language.lower())
            if language is None:
                raise ValueError(f"Unsupported speaker source language: {args.language}")
        if args.speaker_offline:
            from modules.speaker_model_setup import verify_speaker_models
            verify_speaker_models(root, args.speaker_model)
        else:
            from modules.speaker_model_setup import ensure_speaker_models
            ensure_speaker_models(root, args.speaker_model)
        outputs = run(input_path, prefix, root, device=device, model=args.speaker_model, language=language,
                      caption_format=caption_format)
        if args.print_srt_to_console:
            for kind in ("original", "english"):
                path = prefix.with_name(prefix.name + f"_{kind}.srt")
                print(f"{path}:\n{path.read_text(encoding='utf-8')}")
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Speaker pipeline failed: {exc}", file=sys.stderr)
        return 1
    for path in outputs:
        print(path)
    return 0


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
    parser.add_argument("--caption_format", choices=("srt", "ass", "vtt", "all"), default="srt")
    args = parser.parse_args(argv)
    if urlsplit(args.file_input).scheme.lower() in ("http", "https", "rtsp", "rtmp", "ftp"):
        parser.error("Only local recorded files are supported.")
    try:
        outputs = run(args.file_input, args.file_output, args.model_dir, args.nemo_exe,
                      args.device, args.model, args.language, args.caption_format)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Speaker pipeline failed: {exc}", file=sys.stderr)
        return 1
    for path in outputs:
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
