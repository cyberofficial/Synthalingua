"""Offline speaker diarization through NVIDIA's NeMo-Speech.cpp runtime."""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


_MODEL_FOLDER = "Nemotron-3-Diarization"
_RUNTIME_FOLDER = "nemo-speech-0.3.1-windows-x86_64-cpu"
_MODEL_FILE = "Nemotron-3-Diarization.q8_0.gguf"
_EXECUTABLE_RELATIVE_PATH = Path("runtime") / _RUNTIME_FOLDER / "bin" / "nemo-speech.exe"
_RECORDING_ID_FALLBACK = "synthalingua_input"


def _contains_non_ascii(value: str) -> bool:
    try:
        value.encode("ascii")
    except UnicodeEncodeError:
        return True
    return False


def _rttm_segments(output: str, recording_id: str) -> list[tuple[float, float, str]]:
    """Parse RTTM records while retaining independent overlapping speaker rows."""
    prefix = f"SPEAKER {recording_id} "
    segments: list[tuple[float, float, str]] = []

    for line_number, line in enumerate(output.splitlines(), start=1):
        if not line.strip() or not line.startswith("SPEAKER "):
            continue

        if line.startswith(prefix):
            fields = line[len(prefix) :].split()
            if len(fields) < 6:
                raise RuntimeError(f"Malformed RTTM speaker row on line {line_number}: {line!r}")
            start_text, duration_text, speaker_id = fields[1], fields[2], fields[5]
        else:
            # The standard RTTM URI field is one token. This also accepts ordinary
            # names containing spaces when the caller supplied that full ID above.
            fields = line.split()
            if len(fields) < 10:
                raise RuntimeError(f"Malformed RTTM speaker row on line {line_number}: {line!r}")
            start_text, duration_text, speaker_id = fields[3], fields[4], fields[7]

        try:
            start = float(start_text)
            duration = float(duration_text)
        except ValueError as exc:
            raise RuntimeError(f"Invalid RTTM time on line {line_number}: {line!r}") from exc

        if not math.isfinite(start) or not math.isfinite(duration) or start < 0 or duration <= 0:
            raise RuntimeError(f"Invalid RTTM time on line {line_number}: {line!r}")

        segments.append((start, start + duration, speaker_id))

    segments.sort(key=lambda item: (item[0], item[1], item[2]))
    return segments


def _copy_file_new(source: Path, destination: Path) -> None:
    """Copy without replacing any path that happens to exist already."""
    if destination.exists():
        raise FileExistsError(f"Refusing to overwrite staged path: {destination}")

    with source.open("rb") as source_stream, destination.open("xb") as destination_stream:
        shutil.copyfileobj(source_stream, destination_stream)


def _stage_ascii_alias(source: Path, destination: Path) -> Path:
    """Create an ASCII-named hard link, or a local copy when hard links fail."""
    if not _contains_non_ascii(str(source)):
        return source

    if _contains_non_ascii(str(destination)):
        raise RuntimeError(
            "The NeMo runtime requires ASCII file paths, and the project temp path "
            f"is not ASCII: {destination.parent}"
        )

    if destination.exists():
        raise FileExistsError(f"Refusing to overwrite staged path: {destination}")

    try:
        os.link(source, destination)
    except OSError as link_error:
        try:
            _copy_file_new(source, destination)
        except OSError as copy_error:
            raise RuntimeError(
                f"Could not stage Unicode path {source} to ASCII path {destination}: "
                f"hard link failed ({link_error}); copy failed ({copy_error})"
            ) from copy_error

    if _contains_non_ascii(str(destination)):
        raise RuntimeError(f"Could not create an ASCII path for {source}")
    return destination


def _run_runtime(
    executable: Path,
    wav_path: Path,
    model_path: Path,
    recording_id: str,
) -> list[tuple[float, float, str]]:
    command = [
        str(executable),
        "diarize",
        str(wav_path),
        "--model",
        str(model_path),
        "--device",
        "cpu",
        "--preset",
        "v3-offline",
        "--format",
        "rttm",
        "--recording-id",
        recording_id,
    ]

    try:
        completed = subprocess.run(
            command,
            cwd=executable.parent,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise RuntimeError(f"Could not start NeMo-Speech.cpp at {executable}: {exc}") from exc

    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "No diagnostic output."
        raise RuntimeError(
            f"NeMo-Speech.cpp diarization failed with exit code "
            f"{completed.returncode}: {detail}"
        )

    return _rttm_segments(completed.stdout, recording_id)


def diarize(
    wav_path: Path,
    model_dir: Path,
    *,
    nemo_exe: Path | None = None,
) -> list[tuple[float, float, str]]:
    """Return speaker intervals as start/end seconds and RTTM speaker ID.

    ``model_dir`` is the root model directory. The model bundle is stored in
    ``model_dir/Nemotron-3-Diarization``. The input WAV must already be mono,
    16 kHz, signed PCM, as supplied by the recording pipeline's normalizer.
    """
    wav = Path(wav_path).expanduser().resolve(strict=True)
    if not wav.is_file():
        raise FileNotFoundError(f"Diarization input is not a file: {wav}")

    models_root = Path(model_dir).expanduser().resolve()
    bundle_dir = models_root / _MODEL_FOLDER
    model_path = bundle_dir / _MODEL_FILE
    executable = (
        Path(nemo_exe).expanduser().resolve()
        if nemo_exe is not None
        else bundle_dir / _EXECUTABLE_RELATIVE_PATH
    )

    if not model_path.is_file():
        raise FileNotFoundError(
            f"Nemotron model weights are missing: {model_path}. "
            "Run the explicit speaker model setup command first."
        )
    if not executable.is_file():
        raise FileNotFoundError(
            f"NeMo-Speech.cpp runtime is missing: {executable}. "
            "Run the explicit speaker model setup command first or pass nemo_exe."
        )
    recording_id = _RECORDING_ID_FALLBACK
    needs_windows_staging = os.name == "nt" and (
        _contains_non_ascii(str(wav)) or _contains_non_ascii(str(model_path))
    )
    if not needs_windows_staging:
        return _run_runtime(executable, wav, model_path, recording_id)

    project_root = Path(__file__).resolve().parents[1]
    project_temp = project_root / "temp"
    if _contains_non_ascii(str(project_temp)):
        raise RuntimeError(
            "NeMo needs ASCII staging paths for Unicode inputs, but the project temp "
            f"path is not ASCII: {project_temp}"
        )

    project_temp.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="nemo-diar-", dir=project_temp) as scratch_name:
        scratch = Path(scratch_name)
        staged_wav = _stage_ascii_alias(wav, scratch / "input.wav")
        staged_model = _stage_ascii_alias(model_path, scratch / _MODEL_FILE)
        return _run_runtime(executable, staged_wav, staged_model, recording_id)
