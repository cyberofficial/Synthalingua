"""Offline two-speaker overlap separation with stable speaker assignment."""

from __future__ import annotations

import gc
import hashlib
import logging
import math
import warnings
from dataclasses import dataclass
from pathlib import Path

import numpy as np

LOGGER = logging.getLogger(__name__)

SAMPLE_RATE = 16000
MODEL_SUBDIR = Path("SepFormer") / "sepformer-whamr16k"
MODEL_REVISION = "21a5b500c6f52fddc387c5d9e5fb13ffd6f039c5"
MODEL_SHA256 = {
    "hyperparams.yaml": "eeef8d1450e1e06417eda07aa87ded71c6d9f3394852a92805e6aaf5229a50c6",
    "encoder.ckpt": "31d23d395a408b887b8f6ac01e477f00bcba27f95785426359fb52d52f1dc6ed",
    "masknet.ckpt": "e5fb8c690668e5d1bbbc9a8256974577093a09cd08e845e9f30024fdd33472ce",
    "decoder.ckpt": "2d959cb46de5b15f008bf5476cf7c19bc680b310c7e10883e3eddfdbde533cb8",
}

# Every separator call stays at or below ten seconds, including context.
MAX_WINDOW_SAMPLES = 10 * SAMPLE_RATE
CONTEXT_SAMPLES = int(1.25 * SAMPLE_RATE)
CORE_SAMPLES = MAX_WINDOW_SAMPLES - 2 * CONTEXT_SAMPLES
CORE_OVERLAP_SAMPLES = SAMPLE_RATE
MIN_REFERENCE_SAMPLES = int(0.25 * SAMPLE_RATE)
MIN_SIMILARITY = 0.10
MIN_ASSIGNMENT_MARGIN = 0.06


@dataclass
class _Window:
    core_start: int
    core_end: int
    start: int
    end: int
    estimates: np.ndarray


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _load_separator(model_path_text: str, device: str):
    model_path = Path(model_path_text)
    if device not in ("cpu", "cuda"):
        raise ValueError("device must be 'cpu' or 'cuda'.")
    if not model_path.is_dir():
        raise FileNotFoundError(f"Missing local SepFormer model directory: {model_path}")

    for filename, expected in MODEL_SHA256.items():
        path = model_path / filename
        if not path.is_file():
            raise FileNotFoundError(f"Missing SepFormer inference file: {path}")
        actual = _sha256(path)
        if actual != expected:
            raise ValueError(f"SHA-256 mismatch for {path.name}: {actual}")

    try:
        import torch
        from hyperpyyaml import load_hyperpyyaml
        from speechbrain.inference.separation import SepformerSeparation
    except ImportError as exc:
        raise RuntimeError(
            "SpeechBrain separation dependencies are missing from the active Python environment."
        ) from exc

    if device == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("CUDA separation was requested, but CUDA is unavailable.")

    try:
        with (model_path / "hyperparams.yaml").open("r", encoding="utf-8") as source:
            hparams = load_hyperpyyaml(source)
        modules = hparams["modules"]
        for name in ("encoder", "masknet", "decoder"):
            state = torch.load(
                model_path / f"{name}.ckpt",
                map_location="cpu",
                weights_only=True,
            )
            modules[name].load_state_dict(state)
            del state
        separator = SepformerSeparation(
            modules=modules,
            hparams=hparams,
            run_opts={"device": "cuda:0" if device == "cuda" else "cpu"},
        )
        separator.eval()
        del modules, hparams
    except Exception as exc:
        raise RuntimeError(f"Could not load the local SepFormer checkpoint: {exc}") from exc
    return separator


def _cosine_similarity(first: np.ndarray, second: np.ndarray) -> float:
    first = np.asarray(first, dtype=np.float64)
    second = np.asarray(second, dtype=np.float64)
    if first.size == 0 or second.size != first.size:
        return 0.0
    first = first - first.mean()
    second = second - second.mean()
    denominator = float(np.linalg.norm(first) * np.linalg.norm(second))
    if denominator < 1e-12:
        return 0.0
    return abs(float(np.dot(first, second) / denominator))


def _least_squares_gain(source: np.ndarray, target: np.ndarray) -> float | None:
    source = np.asarray(source, dtype=np.float64)
    target = np.asarray(target, dtype=np.float64)
    if source.size == 0 or source.size != target.size:
        return None
    source = source - source.mean()
    target = target - target.mean()
    denominator = float(np.dot(source, source))
    if denominator < 1e-12:
        return None
    gain = float(np.dot(source, target) / denominator)
    return gain if math.isfinite(gain) else None


def _fit_channel_gains(
    estimates: np.ndarray,
    audio: np.ndarray,
    masks: dict[str, np.ndarray],
    speaker_ids: list[str],
    channel_labels: tuple[str, str],
    overlap_mask: np.ndarray,
    start: int,
    end: int,
) -> tuple[float, float]:
    local_audio = audio[start:end].astype(np.float64, copy=False)
    local_estimates = estimates.astype(np.float64, copy=False)
    local_overlap = overlap_mask[start:end]
    gains: list[float | None] = [None, None]

    for channel, speaker in enumerate(channel_labels):
        other = speaker_ids[1] if speaker == speaker_ids[0] else speaker_ids[0]
        solo = masks[speaker][start:end] & ~masks[other][start:end]
        if int(solo.sum()) >= MIN_REFERENCE_SAMPLES:
            gains[channel] = _least_squares_gain(
                local_estimates[solo, channel], local_audio[solo]
            )

    known = [index for index, gain in enumerate(gains) if gain is not None]
    if len(known) == 1:
        known_channel = known[0]
        missing_channel = 1 - known_channel
        fit_mask = local_overlap
        if int(fit_mask.sum()) < 32:
            fit_mask = np.ones(len(local_audio), dtype=bool)
        residual = local_audio[fit_mask] - (
            local_estimates[fit_mask, known_channel] * float(gains[known_channel])
        )
        gains[missing_channel] = _least_squares_gain(
            local_estimates[fit_mask, missing_channel], residual
        )
    elif not known:
        fit_mask = local_overlap
        if int(fit_mask.sum()) >= 32:
            matrix = local_estimates[fit_mask]
            target = local_audio[fit_mask]
            matrix = matrix - matrix.mean(axis=0, keepdims=True)
            target = target - target.mean()
            gains_array, _, rank, singular_values = np.linalg.lstsq(matrix, target, rcond=None)
            if rank == 2 and singular_values[-1] > 0 and singular_values[0] / singular_values[-1] < 1e6:
                gains = [float(gains_array[0]), float(gains_array[1])]

    return tuple(float(gain) if gain is not None else 1.0 for gain in gains)


def _channel_labels_from_solo(
    estimates: np.ndarray,
    audio: np.ndarray,
    masks: dict[str, np.ndarray],
    speaker_ids: list[str],
    start: int,
    end: int,
) -> tuple[str, str] | None:
    reference_scores: dict[str, tuple[float, float]] = {}
    window_start = start
    window_end = end
    for speaker in speaker_ids:
        other = speaker_ids[1] if speaker == speaker_ids[0] else speaker_ids[0]
        solo = masks[speaker][window_start:window_end] & ~masks[other][window_start:window_end]
        if int(solo.sum()) < MIN_REFERENCE_SAMPLES:
            continue
        reference = audio[window_start:window_end][solo]
        reference_scores[speaker] = (
            _cosine_similarity(estimates[solo, 0], reference),
            _cosine_similarity(estimates[solo, 1], reference),
        )

    strong: dict[str, tuple[float, float]] = {}
    for speaker, scores in reference_scores.items():
        if max(scores) >= MIN_SIMILARITY and abs(scores[0] - scores[1]) >= MIN_ASSIGNMENT_MARGIN:
            strong[speaker] = scores

    if not strong:
        return None
    if len(strong) == 1:
        speaker, scores = next(iter(strong.items()))
        labels: list[str | None] = [None, None]
        labels[int(scores[1] > scores[0])] = speaker
        labels[1 - int(scores[1] > scores[0])] = next(
            item for item in speaker_ids if item != speaker
        )
        return labels[0], labels[1]

    first, second = speaker_ids
    first_scores = strong[first]
    second_scores = strong[second]
    keep_score = first_scores[0] + second_scores[1]
    swap_score = first_scores[1] + second_scores[0]
    if abs(keep_score - swap_score) < MIN_ASSIGNMENT_MARGIN:
        return None
    return (first, second) if keep_score > swap_score else (second, first)


def _channel_labels_from_neighbor(
    neighbor: _Window,
    neighbor_labels: tuple[str, str],
    current: _Window,
    overlap_mask: np.ndarray,
) -> tuple[str, str] | None:
    shared_start = max(neighbor.start, current.start)
    shared_end = min(neighbor.end, current.end)
    if shared_end <= shared_start:
        return None
    shared_overlap = overlap_mask[shared_start:shared_end]
    if int(shared_overlap.sum()) < MIN_REFERENCE_SAMPLES:
        return None

    neighbor_values = neighbor.estimates[
        shared_start - neighbor.start : shared_end - neighbor.start
    ][shared_overlap]
    current_values = current.estimates[
        shared_start - current.start : shared_end - current.start
    ][shared_overlap]
    score = np.array(
        [
            [_cosine_similarity(neighbor_values[:, i], current_values[:, j]) for j in range(2)]
            for i in range(2)
        ],
        dtype=np.float64,
    )
    keep = float(score[0, 0] + score[1, 1])
    swap = float(score[0, 1] + score[1, 0])
    margin = abs(keep - swap)
    chosen = score if keep > swap else score[:, ::-1]
    if float(chosen.min()) < 0.04 or float(chosen.mean()) < MIN_SIMILARITY or margin < MIN_ASSIGNMENT_MARGIN:
        return None

    if keep > swap:
        return neighbor_labels
    return neighbor_labels[1], neighbor_labels[0]


def _core_ranges(start: int, end: int) -> list[tuple[int, int]]:
    if end - start <= CORE_SAMPLES:
        return [(start, end)]
    stride = CORE_SAMPLES - CORE_OVERLAP_SAMPLES
    ranges = []
    current = start
    while current < end:
        next_end = min(end, current + CORE_SAMPLES)
        ranges.append((current, next_end))
        if next_end == end:
            break
        current += stride
    return ranges


def _separate_window(separator, audio: np.ndarray, core_start: int, core_end: int) -> _Window:
    start = max(0, core_start - CONTEXT_SAMPLES)
    end = min(len(audio), core_end + CONTEXT_SAMPLES)
    if end - start > MAX_WINDOW_SAMPLES:
        raise RuntimeError("Internal error: SepFormer input window exceeded ten seconds.")

    import torch

    mixture = np.ascontiguousarray(audio[start:end][None, :], dtype=np.float32)
    with torch.inference_mode():
        result = separator.separate_batch(torch.from_numpy(mixture))
    estimates = result[0].detach().cpu().numpy().astype(np.float32, copy=False)
    if estimates.ndim != 2 or estimates.shape != (end - start, 2):
        raise RuntimeError(
            f"Unexpected SepFormer result shape {estimates.shape}; expected {(end - start, 2)}."
        )
    if not np.isfinite(estimates).all():
        raise RuntimeError("SepFormer returned non-finite samples.")
    return _Window(core_start, core_end, start, end, estimates)


def _warn_unresolved(start: int, end: int, reason: str) -> None:
    warnings.warn(
        f"SepFormer left overlap {start / SAMPLE_RATE:.2f}-{end / SAMPLE_RATE:.2f} s silent: {reason}",
        RuntimeWarning,
        stacklevel=2,
    )


def _accumulate_window(
    window: _Window,
    labels: tuple[str, str],
    gains: tuple[float, float],
    index: int,
    ranges: list[tuple[int, int]],
    overlap_mask: np.ndarray,
    sums: dict[str, np.ndarray],
    weights: np.ndarray,
) -> None:
    start, end = window.core_start, window.core_end
    local = window.estimates[start - window.start : end - window.start]
    weight = np.ones(end - start, dtype=np.float32)

    if index > 0:
        previous_end = ranges[index - 1][1]
        fade = max(0, min(end, previous_end) - start)
        if fade:
            weight[:fade] = np.linspace(0.0, 1.0, fade, endpoint=False, dtype=np.float32)
    if index + 1 < len(ranges):
        next_start = ranges[index + 1][0]
        fade = max(0, end - max(start, next_start))
        if fade:
            weight[-fade:] = np.linspace(1.0, 0.0, fade, endpoint=False, dtype=np.float32)

    active = overlap_mask[start:end]
    if not active.any():
        return
    weighted = weight * active
    weights[start:end] += weighted
    for channel, speaker in enumerate(labels):
        sums[speaker][start:end] += local[:, channel] * float(gains[channel]) * weighted


def build_speaker_tracks(
    audio: np.ndarray,
    segments: list[tuple[float, float, str]],
    model_dir: Path,
    *,
    device: str,
) -> dict[str, np.ndarray]:
    """Return aligned single-speaker tracks, separating only diarized overlaps.

    ``audio`` must be mono float32 at 16 kHz. ``segments`` uses seconds and
    backend speaker IDs. Non-overlap activity is copied from the mixture;
    outside each speaker's activity, samples are zero. Unresolved overlap is
    warned about and left silent for both speakers.
    """
    waveform = np.asarray(audio, dtype=np.float32)
    if waveform.ndim != 1 or not waveform.size:
        raise ValueError("audio must be a nonempty flat mono waveform.")
    if not np.isfinite(waveform).all():
        raise ValueError("audio contains non-finite samples.")

    valid: list[tuple[int, int, str]] = []
    for start_seconds, end_seconds, speaker_id in segments:
        start_seconds = float(start_seconds)
        end_seconds = float(end_seconds)
        if not math.isfinite(start_seconds) or not math.isfinite(end_seconds):
            continue
        start = max(0, min(len(waveform), math.floor(start_seconds * SAMPLE_RATE)))
        end = max(0, min(len(waveform), math.ceil(end_seconds * SAMPLE_RATE)))
        speaker = str(speaker_id)
        if end > start and speaker:
            valid.append((start, end, speaker))
    if not valid:
        raise ValueError("No valid speaker segments were provided.")

    speaker_ids = list(dict.fromkeys(speaker for _, _, speaker in valid))
    if len(speaker_ids) > 2:
        raise ValueError("SepFormer overlap separation supports at most two speakers.")

    masks = {speaker: np.zeros(len(waveform), dtype=bool) for speaker in speaker_ids}
    for start, end, speaker in valid:
        masks[speaker][start:end] = True

    tracks = {speaker: np.zeros_like(waveform) for speaker in speaker_ids}
    if len(speaker_ids) == 1:
        active = masks[speaker_ids[0]]
        tracks[speaker_ids[0]][active] = waveform[active]
        return tracks

    first, second = speaker_ids
    overlap_mask = masks[first] & masks[second]
    for speaker, other in ((first, second), (second, first)):
        solo = masks[speaker] & ~masks[other]
        tracks[speaker][solo] = waveform[solo]

    if not overlap_mask.any():
        return tracks

    model_path = (Path(model_dir) / MODEL_SUBDIR).resolve()
    separator = _load_separator(str(model_path), device)
    sums = {speaker: np.zeros_like(waveform) for speaker in speaker_ids}
    weights = np.zeros(len(waveform), dtype=np.float32)
    edges = np.diff(np.pad(overlap_mask.astype(np.int8), (1, 1)))
    run_starts = np.flatnonzero(edges == 1)
    run_ends = np.flatnonzero(edges == -1)

    for run_start, run_end in zip(run_starts, run_ends):
        run_start, run_end = int(run_start), int(run_end)
        ranges = _core_ranges(run_start, run_end)
        if len(ranges) == 1:
            window = _separate_window(separator, waveform, *ranges[0])
            labels = _channel_labels_from_solo(
                window.estimates,
                waveform,
                masks,
                speaker_ids,
                window.start,
                window.end,
            )
            if labels is None:
                _warn_unresolved(run_start, run_end, "nearby solo speaker references were insufficient")
                continue
            gains = _fit_channel_gains(
                window.estimates,
                waveform,
                masks,
                speaker_ids,
                labels,
                overlap_mask,
                window.start,
                window.end,
            )
            _accumulate_window(window, labels, gains, 0, ranges, overlap_mask, sums, weights)
            continue

        first_window = _separate_window(separator, waveform, *ranges[0])
        first_labels = _channel_labels_from_solo(
            first_window.estimates, waveform, masks, speaker_ids, first_window.start, first_window.end
        )
        last_index = len(ranges) - 1
        last_window = _separate_window(separator, waveform, *ranges[last_index])
        last_labels = _channel_labels_from_solo(
            last_window.estimates, waveform, masks, speaker_ids, last_window.start, last_window.end
        )

        if first_labels is not None:
            direction = range(len(ranges))
            anchor_window, anchor_labels = first_window, first_labels
        elif last_labels is not None:
            direction = range(last_index, -1, -1)
            anchor_window, anchor_labels = last_window, last_labels
        else:
            _warn_unresolved(run_start, run_end, "no bounded window contained a reliable solo reference")
            continue

        anchor_index = 0 if anchor_window is first_window else last_index
        anchor_gains = _fit_channel_gains(
            anchor_window.estimates,
            waveform,
            masks,
            speaker_ids,
            anchor_labels,
            overlap_mask,
            anchor_window.start,
            anchor_window.end,
        )
        _accumulate_window(
            anchor_window,
            anchor_labels,
            anchor_gains,
            anchor_index,
            ranges,
            overlap_mask,
            sums,
            weights,
        )
        neighbor_window, neighbor_labels = anchor_window, anchor_labels
        anchor_window = None
        if anchor_index == 0:
            first_window = None
        else:
            last_window = None
        unresolved = False
        for index in direction:
            if index == anchor_index:
                continue
            if index == 0:
                current = first_window
            elif index == last_index:
                current = last_window
            else:
                current = _separate_window(separator, waveform, *ranges[index])
            reference_labels = _channel_labels_from_solo(
                current.estimates, waveform, masks, speaker_ids, current.start, current.end
            )
            continuity_labels = _channel_labels_from_neighbor(
                neighbor_window, neighbor_labels, current, overlap_mask
            )
            if reference_labels is not None and continuity_labels is not None and reference_labels != continuity_labels:
                _warn_unresolved(ranges[index][0], ranges[index][1], "solo-reference and adjacent-window assignments disagreed")
                unresolved = True
                break
            labels = reference_labels or continuity_labels
            if labels is None:
                _warn_unresolved(ranges[index][0], ranges[index][1], "adjacent-window channel continuity was ambiguous")
                unresolved = True
                break
            gains = _fit_channel_gains(
                current.estimates,
                waveform,
                masks,
                speaker_ids,
                labels,
                overlap_mask,
                current.start,
                current.end,
            )
            _accumulate_window(
                current,
                labels,
                gains,
                index,
                ranges,
                overlap_mask,
                sums,
                weights,
            )
            neighbor_window, neighbor_labels = current, labels
        if unresolved:
            LOGGER.warning("Remaining samples in this overlap run are kept silent.")

    for run_start, run_end in zip(run_starts, run_ends):
        run_start, run_end = int(run_start), int(run_end)
        valid = overlap_mask[run_start:run_end] & (weights[run_start:run_end] > 1e-8)
        if not valid.any():
            continue
        run_values = {}
        peak = 0.0
        for speaker in speaker_ids:
            values = sums[speaker][run_start:run_end][valid] / weights[run_start:run_end][valid]
            run_values[speaker] = values
            peak = max(peak, float(np.max(np.abs(values))))
        peak_scale = min(1.0, 0.999 / peak) if peak > 0.999 else 1.0
        if peak_scale < 1.0:
            warnings.warn(
                f"Uniformly scaled overlap {run_start / SAMPLE_RATE:.2f}-{run_end / SAMPLE_RATE:.2f} s by {peak_scale:.4f} to fit PCM range.",
                RuntimeWarning,
                stacklevel=2,
            )
        for speaker in speaker_ids:
            tracks[speaker][run_start:run_end][valid] = run_values[speaker] * peak_scale
    del separator
    gc.collect()
    if device == "cuda":
        import torch

        torch.cuda.empty_cache()
    return tracks
