"""Acquire and validate the pinned local speaker diarization assets."""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys
import tempfile
import urllib.request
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

        _promote_verified_file(staged_path, destination)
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
                    try:
                        os.link(staged, destination)
                    except OSError:
                        if os.name == "nt":
                            os.rename(staged, destination)
                        else:
                            with staged.open("rb") as source, destination.open("xb") as target:
                                shutil.copyfileobj(source, target)

            print(f"extracted and verified runtime: {runtime_root} ({len(entries)} files)")
            return True
    except (OSError, zipfile.BadZipFile, ValueError) as exc:
        print(f"runtime extraction failed: {exc}", file=sys.stderr)
        return False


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
