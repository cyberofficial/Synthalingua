"""Acquire and validate the pinned local speaker diarization assets."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import subprocess
import tempfile
import urllib.request
from urllib.parse import quote, urlencode
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


@dataclass(frozen=True)
class Asset:
    name: str
    relative_path: str
    url: str
    size: int
    sha256: str


ASSETS = (
    Asset(
        name="Nemotron 3 Diarization Q8 GGUF",
        relative_path="Nemotron-3-Diarization/Nemotron-3-Diarization.q8_0.gguf",
        url=(
            "https://huggingface.co/nvidia/Nemotron-3-Diarization/resolve/"
            "52a432672732425e4c19765b9fec9b5810e6f4ba/"
            "Nemotron-3-Diarization.q8_0.gguf"
        ),
        size=107_012_128,
        sha256="08456d9e22cd9a323c0364d98375f3746d6e68507ebb705cd46438c534c7a3a1",
    ),
    Asset(
        name="NeMo-Speech.cpp 0.3.1 Windows CPU runtime archive",
        relative_path=(
            "Nemotron-3-Diarization/"
            "nemo-speech-0.3.1-windows-x86_64-cpu.zip"
        ),
        url=(
            "https://github.com/NVIDIA/NeMo-Speech.cpp/releases/download/v0.3.1/"
            "nemo-speech-0.3.1-windows-x86_64-cpu.zip"
        ),
        size=8_704_456,
        sha256="18b422adc6866fcc0778c6505a5ea0bd5d4e10e4916cde6b8687b63ac25ae3c8",
    ),
    Asset(
        name="SepFormer hyperparameters",
        relative_path="SepFormer/sepformer-whamr16k/hyperparams.yaml",
        url=(
            "https://huggingface.co/speechbrain/sepformer-whamr16k/resolve/"
            "21a5b500c6f52fddc387c5d9e5fb13ffd6f039c5/hyperparams.yaml"
        ),
        size=1_522,
        sha256="eeef8d1450e1e06417eda07aa87ded71c6d9f3394852a92805e6aaf5229a50c6",
    ),
    Asset(
        name="SepFormer encoder checkpoint",
        relative_path="SepFormer/sepformer-whamr16k/encoder.ckpt",
        url=(
            "https://huggingface.co/speechbrain/sepformer-whamr16k/resolve/"
            "21a5b500c6f52fddc387c5d9e5fb13ffd6f039c5/encoder.ckpt"
        ),
        size=17_272,
        sha256="31d23d395a408b887b8f6ac01e477f00bcba27f95785426359fb52d52f1dc6ed",
    ),
    Asset(
        name="SepFormer masknet checkpoint",
        relative_path="SepFormer/sepformer-whamr16k/masknet.ckpt",
        url=(
            "https://huggingface.co/speechbrain/sepformer-whamr16k/resolve/"
            "21a5b500c6f52fddc387c5d9e5fb13ffd6f039c5/masknet.ckpt"
        ),
        size=113_112_646,
        sha256="e5fb8c690668e5d1bbbc9a8256974577093a09cd08e845e9f30024fdd33472ce",
    ),
    Asset(
        name="SepFormer decoder checkpoint",
        relative_path="SepFormer/sepformer-whamr16k/decoder.ckpt",
        url=(
            "https://huggingface.co/speechbrain/sepformer-whamr16k/resolve/"
            "21a5b500c6f52fddc387c5d9e5fb13ffd6f039c5/decoder.ckpt"
        ),
        size=17_272,
        sha256="2d959cb46de5b15f008bf5476cf7c19bc680b310c7e10883e3eddfdbde533cb8",
    ),
)

WHISPER_REPOSITORIES = {
    "tiny": "Systran/faster-whisper-tiny",
    "base": "Systran/faster-whisper-base",
    "small": "Systran/faster-whisper-small",
    "medium": "Systran/faster-whisper-medium",
    "large-v2": "Systran/faster-whisper-large-v2",
    "large-v3": "Systran/faster-whisper-large-v3",
}

# Keep this in step with faster-whisper's official downloader allow patterns.
_WHISPER_REQUIRED_FILES = ("config.json", "model.bin", "tokenizer.json")
_WHISPER_OPTIONAL_FILES = ("preprocessor_config.json",)
_WHISPER_CACHE_FOLDER = "FasterWhisper"
_SETUP_USER_AGENT = "Synthalingua speaker model setup"

_RUNTIME_BIN_MANIFEST = {
    "concrt140.dll": (324208, "2405355f0a58067b258f8df33c327e3a3d716eaac5a3a5aebb757842d85bd376"),
    "ggml-base.dll": (694272, "a0148f7ed26b54a6eb20fa48a4e0b1939a6b59cf76fb652a7d58ce30fc244eeb"),
    "ggml-cpu.dll": (947200, "dcde377816f025dd1155cfe3dedff2ae4ab890b85cd1ae0b7af985423d92e7db"),
    "ggml.dll": (61952, "9f0b76f470e38c7af386f3c92f6366863962d0977aab6f240a9d150c5c306e0c"),
    "llama-common.dll": (8347136, "e9ff073d5c6b632fd736364186330f056a4f4daa589e48b80528121529da08d6"),
    "llama.dll": (2715648, "e16170e05696b01de58fd48bfbc8842ba2b766ebe5c83aaf4fde0f034d8fe978"),
    "msvcp140_1.dll": (35952, "bfad5aef4c63a669e3c140655cdfdf395b6c979b400a447bd5dcb65ed8826c3d"),
    "msvcp140_2.dll": (280200, "3ea06f0ee098b4823cb79599df3780e7f23cce52c19aac31d2a0d47efe33a5e9"),
    "msvcp140_atomic_wait.dll": (50304, "640b2aefced484d0368eea5bdd06addd0658a3a70a49256e560d6923b404a479"),
    "msvcp140_codecvt_ids.dll": (31872, "f2069a52880ec885ee7f0511186100eb7fada0411a2b4948fafea7735b878a18"),
    "msvcp140.dll": (557728, "0f885b509a685d2bbfa652fed26b5fb31d88fbdab0a978c641d1c7b8aa460aa9"),
    "nemo_speech_asr_c.dll": (61440, "35e6670c97f762ee53435f1d350cb8699f1ff3657301204fdfd445358e61f0b3"),
    "nemo_speech_asr.dll": (4351488, "784dee469ecc41005bdc2699fc26a204fd6c6eae482e198c929402cd3fccf3b3"),
    "nemo_speech_nmt_c.dll": (23552, "556714ec8d7cd8b9b53200ee867ba1552aa17baa46c945d2a4b7a6fc1072ab72"),
    "nemo_speech_nmt.dll": (249344, "13a5d2b32ca2ada43b1ec8c3e43e9384502757a5339a57365f18f5a2f606b080"),
    "nemo_speech_speechlm.dll": (3715584, "cbfd4e0c99a5cb435c64ccd20a59c738c647862cb7e4f3c096e4719d598d800d"),
    "nemo_speech_tts.dll": (2102784, "ae97df4ee032eb085c9c597ce513649b1d9e2b69151c2e1af54105fc9217ea46"),
    "vcomp140.dll": (193152, "55aba23cdcd6484fbb06f4155b8ca75adfce7a881f10afd0c49457165e677164"),
    "vcruntime140_1.dll": (49792, "1f2d41c4aa5db0bc33ebf7b66d72943a817d7ce6cbe880502a9403823633093f"),
    "vcruntime140.dll": (124544, "d5e4d9a3e835fa679450145d6a7d94e36573a509317111904d9b3712c30d9066"),
    "nemo-speech.exe": (1866752, "f8e5ec31b3a171ec99e62b8ef87ef4e6cefab7edd09f29ddf1ad2ba19aecd46e"),
}


def _sha256_file(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def _asset_path(root: Path, asset: Asset) -> Path:
    return root.joinpath(*PurePosixPath(asset.relative_path).parts)


def _describe_file(path: Path, expected_size: int, expected_sha256: str) -> str:
    if not path.is_file():
        return "missing"
    size, digest = _sha256_file(path)
    if size == expected_size and digest == expected_sha256:
        return "verified"
    return f"mismatch, found {size} bytes sha256={digest}"


def _promote_verified_file(staged: Path, destination: Path) -> None:
    if destination.exists():
        raise FileExistsError(f"Refusing to overwrite existing path: {destination}")
    try:
        os.link(staged, destination)
    except OSError:
        if os.name == "nt":
            # Windows os.rename refuses to replace an existing destination.
            os.rename(staged, destination)
            return
        with staged.open("rb") as source, destination.open("xb") as target:
            shutil.copyfileobj(source, target)


def _download_asset(asset: Asset, destination: Path) -> bool:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        status = _describe_file(destination, asset.size, asset.sha256)
        if status == "verified":
            print(f"verified, skipping: {destination}")
            return True
        print(f"mismatch, preserved without overwrite: {destination} ({status})", file=sys.stderr)
        return False

    staged_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=".speaker-asset-",
            suffix=".part",
            dir=destination.parent,
            delete=False,
        ) as staged:
            staged_path = Path(staged.name)
            digest = hashlib.sha256()
            size = 0
            request = urllib.request.Request(
                asset.url,
                headers={"User-Agent": "Synthalingua offline speaker model setup"},
            )
            with urllib.request.urlopen(request, timeout=60) as response:
                while chunk := response.read(1024 * 1024):
                    size += len(chunk)
                    if size > asset.size:
                        raise ValueError(
                            f"download exceeded pinned size {asset.size} bytes "
                            f"for {asset.name}"
                        )
                    staged.write(chunk)
                    digest.update(chunk)

        actual_hash = digest.hexdigest()
        if size != asset.size or actual_hash != asset.sha256:
            raise ValueError(
                f"pin mismatch for {asset.name}: expected {asset.size} bytes "
                f"sha256={asset.sha256}, got {size} bytes sha256={actual_hash}"
            )

        if destination.exists():
            status = _describe_file(destination, asset.size, asset.sha256)
            if status == "verified":
                print(f"verified after concurrent setup, skipping: {destination}")
                return True
            print(
                f"mismatch, preserved without overwrite: {destination} ({status})",
                file=sys.stderr,
            )
            return False

        try:
            _promote_verified_file(staged_path, destination)
        except FileExistsError:
            status = _describe_file(destination, asset.size, asset.sha256)
            if status == "verified":
                print(f"verified after concurrent setup, skipping: {destination}")
                return True
            print(
                f"mismatch, preserved without overwrite: {destination} ({status})",
                file=sys.stderr,
            )
            return False
        status = _describe_file(destination, asset.size, asset.sha256)
        if status != "verified":
            print(f"verification failed after staging: {destination} ({status})", file=sys.stderr)
            return False
        print(f"downloaded and verified: {destination}")
        return True
    except Exception as exc:
        print(f"download failed for {asset.name}: {exc}", file=sys.stderr)
        return False
    finally:
        if staged_path is not None:
            try:
                staged_path.unlink(missing_ok=True)
            except OSError:
                pass


def _runtime_entries(archive: Path) -> list[tuple[zipfile.ZipInfo, Path, int, str]]:
    expected_top_level = "nemo-speech-0.3.1-windows-x86_64-cpu"
    entries: list[tuple[zipfile.ZipInfo, Path, int, str]] = []
    with zipfile.ZipFile(archive) as bundle:
        for info in bundle.infolist():
            if info.is_dir():
                continue
            if "\\" in info.filename:
                raise ValueError(f"Unsafe path in runtime archive: {info.filename!r}")
            relative = PurePosixPath(info.filename)
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError(f"Unsafe path in runtime archive: {info.filename!r}")
            if (
                len(relative.parts) < 2
                or relative.parts[0] != expected_top_level
                or any(":" in part for part in relative.parts)
            ):
                raise ValueError(f"Unexpected path in runtime archive: {info.filename!r}")
            digest = hashlib.sha256()
            size = 0
            with bundle.open(info) as stream:
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    digest.update(chunk)
            if size != info.file_size:
                raise ValueError(f"Size mismatch inside runtime archive: {info.filename}")
            entries.append((info, Path(*relative.parts), size, digest.hexdigest()))
    return entries


def _prepare_runtime(archive: Path, *, check_only: bool) -> bool:
    runtime_root = archive.parent / "runtime"
    try:
        with zipfile.ZipFile(archive) as bundle:
            entries = _runtime_entries(archive)
            missing: list[tuple[zipfile.ZipInfo, Path, int, str]] = []
            mismatches: list[str] = []
            for info, relative, size, digest in entries:
                destination = runtime_root / relative
                if not destination.exists():
                    missing.append((info, relative, size, digest))
                    continue
                if not destination.is_file():
                    mismatches.append(
                        f"{destination}: expected a regular file, found another path type"
                    )
                    continue
                actual_size, actual_hash = _sha256_file(destination)
                if actual_size != size or actual_hash != digest:
                    mismatches.append(
                        f"{destination}: found {actual_size} bytes sha256={actual_hash}"
                    )

            if mismatches:
                for mismatch in mismatches:
                    print(f"runtime mismatch, preserved without overwrite: {mismatch}", file=sys.stderr)
                return False

            if check_only:
                if missing:
                    for _, relative, _, _ in missing:
                        print(f"runtime file missing: {runtime_root / relative}")
                    return False
                print(f"verified runtime extraction: {runtime_root} ({len(entries)} files)")
                return True

            if not missing:
                print(f"verified runtime extraction: {runtime_root} ({len(entries)} files)")
                return True

            runtime_root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".runtime-stage-", dir=runtime_root) as stage_name:
                stage_root = Path(stage_name)
                for info, relative, size, digest in missing:
                    staged = stage_root / relative
                    staged.parent.mkdir(parents=True, exist_ok=True)
                    staged_size = 0
                    staged_digest = hashlib.sha256()
                    with bundle.open(info) as source, staged.open("xb") as target:
                        while chunk := source.read(1024 * 1024):
                            staged_size += len(chunk)
                            target.write(chunk)
                            staged_digest.update(chunk)
                    if staged_size != size or staged_digest.hexdigest() != digest:
                        print(f"runtime archive entry verification failed: {info.filename}", file=sys.stderr)
                        return False

                for _, relative, _, _ in missing:
                    staged = stage_root / relative
                    destination = runtime_root / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    if destination.exists():
                        expected_size = next(entry[2] for entry in entries if entry[1] == relative)
                        expected_digest = next(entry[3] for entry in entries if entry[1] == relative)
                        actual_status = _describe_file(
                            destination,
                            expected_size,
                            expected_digest,
                        )
                        if actual_status != "verified":
                            print(
                                f"runtime mismatch, preserved without overwrite: "
                                f"{destination} ({actual_status})",
                                file=sys.stderr,
                            )
                            return False
                        continue
                    expected_size = next(entry[2] for entry in entries if entry[1] == relative)
                    expected_digest = next(entry[3] for entry in entries if entry[1] == relative)
                    try:
                        os.link(staged, destination)
                    except OSError:
                        if destination.exists():
                            actual_status = _describe_file(
                                destination,
                                expected_size,
                                expected_digest,
                            )
                            if actual_status == "verified":
                                continue
                            print(
                                f"runtime mismatch, preserved without overwrite: "
                                f"{destination} ({actual_status})",
                                file=sys.stderr,
                            )
                            return False
                        if os.name == "nt":
                            try:
                                os.rename(staged, destination)
                            except FileExistsError:
                                actual_status = _describe_file(
                                    destination,
                                    expected_size,
                                    expected_digest,
                                )
                                if actual_status == "verified":
                                    continue
                                print(
                                    f"runtime mismatch, preserved without overwrite: "
                                    f"{destination} ({actual_status})",
                                    file=sys.stderr,
                                )
                                return False
                        else:
                            try:
                                with staged.open("rb") as source, destination.open("xb") as target:
                                    shutil.copyfileobj(source, target)
                            except FileExistsError:
                                actual_status = _describe_file(
                                    destination,
                                    expected_size,
                                    expected_digest,
                                )
                                if actual_status == "verified":
                                    continue
                                print(
                                    f"runtime mismatch, preserved without overwrite: "
                                    f"{destination} ({actual_status})",
                                    file=sys.stderr,
                                )
                                return False

            print(f"extracted and verified runtime: {runtime_root} ({len(entries)} files)")
            return True
    except (OSError, zipfile.BadZipFile, ValueError) as exc:
        print(f"runtime extraction failed: {exc}", file=sys.stderr)
        return False


def _whisper_repository(model: str) -> str:
    if not isinstance(model, str) or model not in WHISPER_REPOSITORIES:
        supported = ", ".join(WHISPER_REPOSITORIES)
        raise ValueError(f"Unsupported multilingual FasterWhisper model {model!r}. Choose one of: {supported}.")
    return WHISPER_REPOSITORIES[model]


def _whisper_repo_paths(root: Path, model: str) -> tuple[Path, Path]:
    repo_id = _whisper_repository(model)
    repo_name = "models--" + repo_id.replace("/", "--")
    repo = root / _WHISPER_CACHE_FOLDER / repo_name
    return repo, repo / "refs" / "main"


def _whisper_snapshot_content_status(
    snapshot: Path,
    *,
    require_preprocessor: bool = False,
) -> tuple[list[str], list[str]]:
    missing: list[str] = []
    problems: list[str] = []
    if not snapshot.is_dir():
        return [f"missing snapshot directory: {snapshot}"], []

    for name in _WHISPER_REQUIRED_FILES:
        path = snapshot / name
        if not path.exists():
            missing.append(f"missing FasterWhisper file: {path}")
        elif not path.is_file():
            problems.append(f"expected a regular FasterWhisper file: {path}")
        else:
            try:
                if path.stat().st_size <= 0:
                    problems.append(f"FasterWhisper file is empty: {path}")
            except OSError as exc:
                problems.append(f"could not inspect FasterWhisper file {path}: {exc}")

    vocabulary_files = sorted(snapshot.glob("vocabulary.*"))
    if not vocabulary_files:
        missing.append(f"missing FasterWhisper vocabulary file: {snapshot / 'vocabulary.*'}")
    for path in vocabulary_files:
        if not path.is_file():
            problems.append(f"expected a regular FasterWhisper vocabulary file: {path}")
            continue
        try:
            if path.stat().st_size <= 0:
                problems.append(f"FasterWhisper vocabulary file is empty: {path}")
        except OSError as exc:
            problems.append(f"could not inspect FasterWhisper file {path}: {exc}")

    config_path = snapshot / "config.json"
    if config_path.is_file():
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
            required_keys = ("lang_ids", "suppress_ids", "suppress_ids_begin")
            absent = [key for key in required_keys if key not in config]
            if absent:
                problems.append(
                    f"invalid FasterWhisper config {config_path}, missing keys: {', '.join(absent)}"
                )
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            problems.append(f"invalid FasterWhisper config {config_path}: {exc}")

    tokenizer_path = snapshot / "tokenizer.json"
    if tokenizer_path.is_file():
        try:
            json.loads(tokenizer_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            problems.append(f"invalid FasterWhisper tokenizer {tokenizer_path}: {exc}")

    preprocessor_path = snapshot / "preprocessor_config.json"
    if require_preprocessor and not preprocessor_path.exists():
        missing.append(f"missing FasterWhisper file: {preprocessor_path}")
    if preprocessor_path.exists():
        if not preprocessor_path.is_file():
            problems.append(f"expected a regular FasterWhisper file: {preprocessor_path}")
        else:
            try:
                json.loads(preprocessor_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                problems.append(f"invalid FasterWhisper preprocessor config {preprocessor_path}: {exc}")

    return missing, problems


def _local_whisper_snapshot_status(
    root: Path,
    model: str,
) -> tuple[Path | None, str | None, list[str], list[str]]:
    repo, ref = _whisper_repo_paths(root, model)
    missing: list[str] = []
    problems: list[str] = []
    if not ref.exists():
        missing.append(f"missing FasterWhisper reference: {ref}")
        return None, None, missing, problems
    if not ref.is_file():
        problems.append(f"expected a regular FasterWhisper reference file: {ref}")
        return None, None, missing, problems
    try:
        revision = ref.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError) as exc:
        problems.append(f"could not read FasterWhisper reference {ref}: {exc}")
        return None, None, missing, problems
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        problems.append(f"invalid FasterWhisper revision in {ref}: {revision!r}")
        return None, None, missing, problems

    snapshot = repo / "snapshots" / revision
    missing, problems = _whisper_snapshot_content_status(
        snapshot,
        require_preprocessor=model == "large-v3",
    )
    return snapshot, revision, missing, problems


def _git_blob_sha1(path: Path, size: int) -> str:
    digest = hashlib.sha1()
    digest.update(f"blob {size}\0".encode("ascii"))
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _whisper_file_pin(metadata: dict) -> tuple[int, str, str]:
    lfs = metadata.get("lfs") or {}
    size = metadata.get("size")
    if size is None:
        size = lfs.get("size")
    if not isinstance(size, int) or size < 0:
        raise ValueError(f"Hugging Face did not provide a valid size for {metadata.get('rfilename')!r}.")
    if lfs:
        expected = lfs.get("sha256")
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise ValueError(f"Hugging Face did not provide a valid LFS SHA-256 for {metadata.get('rfilename')!r}.")
        if lfs.get("size", size) != size:
            raise ValueError(f"Hugging Face size metadata disagrees for {metadata.get('rfilename')!r}.")
        return size, "sha256", expected

    expected = metadata.get("blobId")
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{40}", expected):
        raise ValueError(f"Hugging Face did not provide a valid Git blob ID for {metadata.get('rfilename')!r}.")
    return size, "git-sha1", expected


def _whisper_file_status(path: Path, metadata: dict) -> str:
    if not path.exists():
        return "missing"
    if not path.is_file():
        return "mismatch, expected a regular file"
    try:
        size, digest_kind, expected = _whisper_file_pin(metadata)
        actual_size = path.stat().st_size
        if actual_size != size:
            return f"mismatch, found {actual_size} bytes, expected {size}"
        actual = hashlib.sha256() if digest_kind == "sha256" else None
        if actual is not None:
            with path.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    actual.update(chunk)
            actual_digest = actual.hexdigest()
        else:
            actual_digest = _git_blob_sha1(path, size)
        if actual_digest != expected:
            return f"mismatch, found {digest_kind}={actual_digest}, expected {expected}"
        return "verified"
    except OSError as exc:
        return f"could not verify file: {exc}"


def _fetch_whisper_manifest(repo_id: str, revision: str) -> tuple[str, dict[str, dict]]:
    query = urlencode({"blobs": "true"})
    url = (
        f"https://huggingface.co/api/models/{repo_id}/revision/"
        f"{quote(revision, safe='')}?{query}"
    )
    request = urllib.request.Request(url, headers={"User-Agent": _SETUP_USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            if response.status != 200:
                raise RuntimeError(f"model metadata request returned HTTP {response.status}")
            body = response.read(8 * 1024 * 1024 + 1)
    except Exception as exc:
        raise RuntimeError(f"could not retrieve public model metadata for {repo_id}: {exc}") from exc
    if len(body) > 8 * 1024 * 1024:
        raise RuntimeError(f"public model metadata for {repo_id} exceeded the 8 MiB safety limit")
    try:
        info = json.loads(body)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"public model metadata for {repo_id} was not valid JSON: {exc}") from exc

    commit = info.get("sha")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise RuntimeError(f"public model metadata for {repo_id} has an invalid revision")
    if revision != "main" and commit != revision:
        raise RuntimeError(f"Hugging Face returned revision {commit} while resolving pinned revision {revision}")

    required = set(_WHISPER_REQUIRED_FILES)
    selected: dict[str, dict] = {}
    for item in info.get("siblings", []):
        name = item.get("rfilename")
        if not isinstance(name, str):
            continue
        if name not in required | set(_WHISPER_OPTIONAL_FILES) and not name.startswith("vocabulary."):
            continue
        if PurePosixPath(name).parts != (name,) or "\\" in name or ":" in name:
            raise RuntimeError(f"unsafe FasterWhisper file path from Hugging Face: {name!r}")
        if name in selected:
            raise RuntimeError(f"duplicate FasterWhisper file in Hugging Face metadata: {name}")
        _whisper_file_pin(item)
        selected[name] = item

    missing = sorted(required - set(selected))
    if not any(name.startswith("vocabulary.") for name in selected):
        missing.append("vocabulary.*")
    if missing:
        raise RuntimeError(f"public model {repo_id} is missing required inference files: {', '.join(missing)}")
    return commit, selected


def _download_whisper_file(repo_id: str, revision: str, name: str, metadata: dict, destination: Path) -> None:
    size, digest_kind, expected_digest = _whisper_file_pin(metadata)
    if destination.exists():
        status = _whisper_file_status(destination, metadata)
        if status == "verified":
            print(f"verified FasterWhisper file, skipping: {destination}")
            return
        raise RuntimeError(f"FasterWhisper cache mismatch, preserved without overwrite: {destination} ({status})")

    destination.parent.mkdir(parents=True, exist_ok=True)
    staged_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=".speaker-fw-",
            suffix=".part",
            dir=destination.parent,
            delete=False,
        ) as staged:
            staged_path = Path(staged.name)
            sha256 = hashlib.sha256()
            git_sha1 = hashlib.sha1()
            git_sha1.update(f"blob {size}\0".encode("ascii"))
            downloaded = 0
            url = (
                f"https://huggingface.co/{repo_id}/resolve/{revision}/"
                f"{quote(name, safe='')}?download=true"
            )
            request = urllib.request.Request(url, headers={"User-Agent": _SETUP_USER_AGENT})
            with urllib.request.urlopen(request, timeout=60) as response:
                if response.status != 200:
                    raise RuntimeError(f"model file request returned HTTP {response.status}")
                while chunk := response.read(1024 * 1024):
                    downloaded += len(chunk)
                    if downloaded > size:
                        raise RuntimeError(f"download exceeded the pinned size {size} bytes for {name}")
                    staged.write(chunk)
                    sha256.update(chunk)
                    git_sha1.update(chunk)

        actual_digest = sha256.hexdigest() if digest_kind == "sha256" else git_sha1.hexdigest()
        if downloaded != size or actual_digest != expected_digest:
            raise RuntimeError(
                f"FasterWhisper pin mismatch for {name}: expected {size} bytes {digest_kind}={expected_digest}, "
                f"got {downloaded} bytes {digest_kind}={actual_digest}"
            )
        if destination.exists():
            status = _whisper_file_status(destination, metadata)
            if status == "verified":
                print(f"verified FasterWhisper file after concurrent setup, skipping: {destination}")
                return
            raise RuntimeError(
                f"FasterWhisper cache mismatch, preserved without overwrite: {destination} ({status})"
            )
        try:
            _promote_verified_file(staged_path, destination)
        except FileExistsError:
            status = _whisper_file_status(destination, metadata)
            if status == "verified":
                print(f"verified FasterWhisper file after concurrent setup, skipping: {destination}")
                return
            raise RuntimeError(
                f"FasterWhisper cache mismatch, preserved without overwrite: {destination} ({status})"
            )
        status = _whisper_file_status(destination, metadata)
        if status != "verified":
            raise RuntimeError(f"FasterWhisper verification failed after staging {destination}: {status}")
        print(f"downloaded and verified FasterWhisper file: {destination}")
    finally:
        if staged_path is not None:
            try:
                staged_path.unlink(missing_ok=True)
            except OSError:
                pass


def _ensure_whisper_snapshot(root: Path, model: str) -> Path:
    repo_id = _whisper_repository(model)
    repo, ref = _whisper_repo_paths(root, model)
    revision = "main"
    if ref.exists():
        if not ref.is_file():
            raise RuntimeError(f"FasterWhisper reference is not a regular file, preserved: {ref}")
        try:
            revision = ref.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError) as exc:
            raise RuntimeError(f"could not read FasterWhisper reference {ref}: {exc}") from exc
        if not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise RuntimeError(f"invalid FasterWhisper revision in {ref}: {revision!r}; file was preserved")
        snapshot = repo / "snapshots" / revision
        missing, problems = _whisper_snapshot_content_status(
            snapshot,
            require_preprocessor=model == "large-v3",
        )
        if problems:
            raise RuntimeError("FasterWhisper cache is corrupt and was preserved:\r\n- " + "\r\n- ".join(problems))
        if not missing:
            print(f"verified local FasterWhisper snapshot: {snapshot}")
            return snapshot

    commit, files = _fetch_whisper_manifest(repo_id, revision)
    if revision != "main" and commit != revision:
        raise RuntimeError(f"FasterWhisper cache revision changed while resolving {repo_id}")
    snapshot = repo / "snapshots" / commit
    snapshot.mkdir(parents=True, exist_ok=True)

    mismatches: list[str] = []
    missing_files: list[tuple[str, dict]] = []
    for name, metadata in files.items():
        path = snapshot / name
        status = _whisper_file_status(path, metadata)
        if status == "missing":
            missing_files.append((name, metadata))
        elif status != "verified":
            mismatches.append(f"{path} ({status})")
    if mismatches:
        raise RuntimeError(
            "FasterWhisper cache mismatch, existing files were preserved:\r\n- " + "\r\n- ".join(mismatches)
        )

    for name, metadata in missing_files:
        _download_whisper_file(repo_id, commit, name, metadata, snapshot / name)

    missing, problems = _whisper_snapshot_content_status(
        snapshot,
        require_preprocessor=model == "large-v3",
    )
    if missing or problems:
        details = problems + missing
        raise RuntimeError("FasterWhisper snapshot is incomplete:\r\n- " + "\r\n- ".join(details))

    ref.parent.mkdir(parents=True, exist_ok=True)
    if ref.exists():
        if not ref.is_file() or ref.read_text(encoding="ascii").strip() != commit:
            raise RuntimeError(f"FasterWhisper reference changed during setup, preserved: {ref}")
    else:
        try:
            with ref.open("x", encoding="ascii", newline="\r\n") as stream:
                stream.write(commit + "\r\n")
        except FileExistsError:
            if not ref.is_file() or ref.read_text(encoding="ascii").strip() != commit:
                raise RuntimeError(f"FasterWhisper reference changed during setup, preserved: {ref}")
    print(f"FasterWhisper snapshot ready: {snapshot}")
    return snapshot


def _runtime_bin(root: Path) -> Path:
    return (
        root
        / "Nemotron-3-Diarization"
        / "runtime"
        / "nemo-speech-0.3.1-windows-x86_64-cpu"
        / "bin"
    )


def _verify_local_runtime(root: Path) -> list[str]:
    bin_dir = _runtime_bin(root)
    problems: list[str] = []
    statuses: dict[str, str] = {}
    for name, (size, digest) in _RUNTIME_BIN_MANIFEST.items():
        path = bin_dir / name
        status = _describe_file(path, size, digest)
        statuses[name] = status
        if status == "missing":
            problems.append(f"missing NeMo-Speech runtime file: {path}")
        elif status != "verified":
            problems.append(f"NeMo-Speech runtime file mismatch, preserved: {path} ({status})")
    executable = bin_dir / "nemo-speech.exe"
    if statuses.get("nemo-speech.exe") == "verified":
        try:
            result = subprocess.run(
                [str(executable), "--version"],
                cwd=str(bin_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
                check=False,
            )
            output = (result.stdout + result.stderr).decode("utf-8", errors="replace").strip()
            if result.returncode != 0 or "0.3.1" not in output:
                problems.append(
                    f"NeMo-Speech runtime preflight failed with exit {result.returncode}: "
                    f"{output[:500] or 'no version output'}"
                )
        except (OSError, subprocess.SubprocessError) as exc:
            problems.append(f"NeMo-Speech runtime could not be started: {exc}")
    return problems


def verify_speaker_models(model_dir: Path, model: str) -> None:
    """Verify inference assets locally without network access or writes."""
    _whisper_repository(model)
    root = Path(model_dir).expanduser().resolve()
    problems: list[str] = []
    for asset in ASSETS:
        if asset.relative_path == ASSETS[1].relative_path:
            continue
        path = _asset_path(root, asset)
        status = _describe_file(path, asset.size, asset.sha256)
        if status != "verified":
            problems.append(f"{path}: {status}")

    problems.extend(_verify_local_runtime(root))
    _, _, missing, snapshot_problems = _local_whisper_snapshot_status(root, model)
    problems.extend(snapshot_problems)
    problems.extend(missing)
    if problems:
        raise RuntimeError("Speaker model cache is not ready (local-only verification):\r\n- " + "\r\n- ".join(problems))
    print(f"verified local speaker models and FasterWhisper {model} snapshot")


def ensure_speaker_models(model_dir: Path, model: str) -> None:
    """Verify or acquire all local inference assets before speaker processing."""
    _whisper_repository(model)
    root = Path(model_dir).expanduser().resolve()
    if root.exists() and not root.is_dir():
        raise NotADirectoryError(f"Models root is not a directory: {root}")

    core_assets = [asset for asset in ASSETS if asset.relative_path != ASSETS[1].relative_path]
    statuses: dict[str, str] = {}
    errors: list[str] = []
    for asset in core_assets:
        path = _asset_path(root, asset)
        status = _describe_file(path, asset.size, asset.sha256)
        statuses[asset.relative_path] = status
        if status not in ("verified", "missing"):
            errors.append(f"{path}: {status}; existing file was preserved")

    runtime_problems = _verify_local_runtime(root)
    archive_path = _asset_path(root, ASSETS[1])
    archive_status = _describe_file(archive_path, ASSETS[1].size, ASSETS[1].sha256)
    if runtime_problems and archive_status not in ("verified", "missing"):
        errors.append(
            f"NeMo-Speech runtime is incomplete and its archive is mismatched: "
            f"{archive_path} ({archive_status}); existing file was preserved"
        )

    _, _, _, whisper_problems = _local_whisper_snapshot_status(root, model)
    errors.extend(whisper_problems)
    if errors:
        raise RuntimeError("Speaker model setup stopped before downloading because the cache has mismatches:\r\n- "
                           + "\r\n- ".join(errors))

    for asset in core_assets:
        path = _asset_path(root, asset)
        if statuses[asset.relative_path] == "verified":
            print(f"verified, skipping: {path}")
            continue
        if not _download_asset(asset, path):
            errors.append(f"could not acquire pinned asset: {path}")

    if not runtime_problems:
        print("verified extracted NeMo-Speech runtime; installer archive is not needed")
    else:
        if archive_status == "missing" and not _download_asset(ASSETS[1], archive_path):
            errors.append(f"could not acquire NeMo-Speech runtime archive: {archive_path}")
        archive_status = _describe_file(archive_path, ASSETS[1].size, ASSETS[1].sha256)
        if archive_status != "verified":
            errors.append(f"NeMo-Speech runtime archive is not ready: {archive_path} ({archive_status})")
        elif not _prepare_runtime(archive_path, check_only=False):
            errors.append(f"could not verify or extract NeMo-Speech runtime from {archive_path}")
        else:
            runtime_problems = _verify_local_runtime(root)
            errors.extend(runtime_problems)

    if errors:
        raise RuntimeError("Speaker model setup could not finish:\r\n- " + "\r\n- ".join(errors))

    try:
        _ensure_whisper_snapshot(root, model)
        verify_speaker_models(root, model)
    except Exception as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        raise RuntimeError(f"Speaker model setup failed for FasterWhisper {model}: {exc}") from exc


def _resolve_model_root(model_dir: str | None) -> Path:
    from .run_manager import models_dir

    return Path(models_dir(model_dir)).expanduser().resolve()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Download the pinned local Nemotron and SepFormer speaker models. "
            "This command accesses the network only when a required file is missing."
        )
    )
    parser.add_argument(
        "--model_dir",
        help="models root directory; defaults to run_manager.models_dir(None)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify the local cache without using the network or writing files",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    root = _resolve_model_root(args.model_dir)
    print(f"models root: {root}")
    failed = False
    for asset in ASSETS:
        path = _asset_path(root, asset)
        status = _describe_file(path, asset.size, asset.sha256)
        if status == "verified":
            print(f"verified, skipping: {path}")
            continue
        if status != "missing":
            print(f"mismatch, preserved without overwrite: {path} ({status})", file=sys.stderr)
            failed = True
            continue
        if args.check:
            print(f"missing: {path}")
            failed = True
            continue
        if not _download_asset(asset, path):
            failed = True

    archive_asset = ASSETS[1]
    archive_path = _asset_path(root, archive_asset)
    archive_status = _describe_file(archive_path, archive_asset.size, archive_asset.sha256)
    if archive_status == "verified":
        if not _prepare_runtime(archive_path, check_only=args.check):
            failed = True
    else:
        print(f"runtime extraction unavailable: pinned archive is {archive_status}")
        failed = True

    if failed:
        return 1
    print("all pinned speaker model assets are ready")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
