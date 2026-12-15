"""Install the externally supplied retrain-v2 bundle (archive or folder) into the volume."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

ARCHIVE = "retrain-v2-serving.tar.gz"
FOLDER = "retrain-serving/serving"  # already unpacked copy, next to the archive
RUN_ID = "retrain-v2"
TABLES = ("items", "aliases", "als_items", "item_neighbors", "work_languages")


def validate_serving(folder: Path):
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    if (
        manifest.get("run_id") != RUN_ID
        or manifest.get("book_id_namespace") != "book_id_csv"
        or manifest.get("ranking") != "experiment_rrf"
        or manifest.get("experiment_weights") != {"item_item": 1.0}
        or int(manifest.get("items", 0)) <= 0
    ):
        raise ValueError("Expected retrain-v2 item_item serving manifest")
    for table in TABLES:
        parts = list((folder / table).glob("*.parquet"))
        if not parts:
            raise ValueError(f"Serving table missing: {table}")
        for part in parts:
            with part.open("rb") as handle:
                if handle.read(4) != b"PAR1":
                    raise ValueError(f"Not a real Parquet file: {part}")
    return manifest


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _finish(stage: Path, target: Path, digest: str) -> Path:
    manifest = validate_serving(stage / "serving")
    (stage / "manifest.json").write_text(
        json.dumps(
            {"run_id": RUN_ID, "status": "serving-ready", "serving": "serving/manifest.json"}
        ),
        encoding="utf-8",
    )
    (stage / "install.json").write_text(json.dumps({"sha256": digest}), encoding="utf-8")
    stage.rename(target)
    print("Installed", RUN_ID, "works", manifest["items"], flush=True)
    return target


def install_folder(root: Path, folder: Path) -> Path:
    """Same as ``install`` for an unpacked ``serving`` folder; its manifest identifies it."""
    validate_serving(folder)
    digest = _sha256(folder / "manifest.json")
    target = root / "artifacts" / RUN_ID
    if target.exists():
        if _sha256(target / "serving/manifest.json") != digest:
            raise ValueError("Installed retrain-v2 differs from folder; preserve it first")
        validate_serving(target / "serving")
        print("Reusing verified bundle", target, flush=True)
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    size = sum(f.stat().st_size for f in folder.rglob("*") if f.is_file())
    if shutil.disk_usage(target.parent).free < size + 512 * 2**20:
        raise OSError("Insufficient disk to copy serving bundle")
    print("Installing bundle from folder", folder, flush=True)
    with tempfile.TemporaryDirectory(prefix=".bundle-", dir=target.parent) as temporary:
        stage = Path(temporary) / "stage"
        shutil.copytree(folder, stage / "serving")
        return _finish(stage, target, digest)


def install(root: Path, archive: Path) -> Path:
    if not archive.is_file():
        if (archive.parent / FOLDER).is_dir():
            return install_folder(root, archive.parent / FOLDER)
        raise FileNotFoundError(
            f"Put {ARCHIVE} or the {FOLDER}/ folder in model/deployment_assets/ before "
            "starting Docker. The model files are shared separately from Git."
        )
    digest = _sha256(archive)
    target = root / "artifacts" / RUN_ID
    receipt = target / "install.json"
    if target.exists():
        if not receipt.is_file() or json.loads(receipt.read_text())["sha256"] != digest:
            raise ValueError(
                "Installed retrain-v2 differs from archive; preserve it before replacing"
            )
        validate_serving(target / "serving")
        print("Reusing verified bundle", target, flush=True)
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    print("Installing bundle", archive.name, "sha256", digest, flush=True)
    with tempfile.TemporaryDirectory(prefix=".bundle-", dir=target.parent) as temporary:
        stage = Path(temporary)
        with tarfile.open(archive, "r:gz") as tar:
            seen = set()
            for member in tar:
                path = PurePosixPath(member.name)
                if (
                    path.is_absolute()
                    or ".." in path.parts
                    or "\\" in member.name
                    or not path.parts
                    or path.parts[0] != "serving"
                    or not (member.isdir() or member.isfile())
                ):
                    raise ValueError(f"Invalid bundle member: {member.name}")
                key = path.as_posix()
                if key in seen:
                    raise ValueError(f"Duplicate bundle member: {key}")
                seen.add(key)
                output = stage.joinpath(*path.parts)
                if member.isdir():
                    output.mkdir(parents=True, exist_ok=True)
                    continue
                if shutil.disk_usage(stage).free < member.size + 512 * 2**20:
                    raise OSError("Insufficient disk to unpack serving bundle")
                output.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    raise ValueError(f"Missing tar content: {key}")
                with source, output.open("wb") as dest:
                    shutil.copyfileobj(source, dest)
        return _finish(stage, target, digest)


if __name__ == "__main__":
    install(
        Path(__file__).resolve().parents[1],
        Path(os.getenv("MODEL_ARCHIVE", "/app/deployment_assets/" + ARCHIVE)),
    )
