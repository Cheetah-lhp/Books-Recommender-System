"""External archive installation is atomic, repeatable and rejects unsafe tar paths."""

import io
import json
import tarfile
from pathlib import Path

import pytest

from scripts.setup_model_bundle import TABLES, install


def archive_at(tmp_path, unsafe=False, run_id="retrain-v2"):
    archive = tmp_path / "bundle.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        manifest = {
            "run_id": run_id,
            "items": 10,
            "book_id_namespace": "book_id_csv",
            "ranking": "experiment_rrf",
            "experiment_weights": {"item_item": 1.0},
        }
        files = {"serving/manifest.json": json.dumps(manifest).encode()}
        files.update({f"serving/{table}/part.parquet": b"PAR1fake" for table in TABLES})
        if unsafe:
            files["../escape"] = b"bad"
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return archive


def test_install_archive_reuses_receipt_and_preserves_serving_manifest(tmp_path):
    archive = archive_at(tmp_path)
    target = install(tmp_path, archive)
    assert install(tmp_path, archive) == target
    assert json.loads((target / "serving/manifest.json").read_text())["items"] == 10
    assert json.loads((target / "manifest.json").read_text())["status"] == "serving-ready"
    (target / "serving/item_neighbors/part.parquet").write_bytes(b"pointer")
    with pytest.raises(ValueError, match="Parquet"):
        install(tmp_path, archive)


@pytest.mark.parametrize("unsafe,run_id", [(True, "retrain-v2"), (False, "other")])
def test_rejects_unsafe_or_wrong_bundle_without_install(tmp_path, unsafe, run_id):
    with pytest.raises(ValueError):
        install(tmp_path, archive_at(tmp_path, unsafe, run_id))
    assert not (tmp_path / "artifacts/retrain-v2").exists()
    assert not (tmp_path / "escape").exists()


def test_missing_bundle_message(tmp_path):
    with pytest.raises(FileNotFoundError, match="deployment_assets"):
        install(tmp_path, Path(tmp_path / "missing.tar.gz"))


def test_installs_unpacked_folder_when_archive_is_absent(tmp_path):
    folder = tmp_path / "retrain-serving" / "serving"
    with tarfile.open(archive_at(tmp_path / "."), "r:gz") as tar:
        tar.extractall(tmp_path / "retrain-serving", filter="data")
    (tmp_path / "bundle.tar.gz").unlink()
    missing = tmp_path / "retrain-v2-serving.tar.gz"
    target = install(tmp_path, missing)
    assert install(tmp_path, missing) == target
    assert json.loads((target / "serving/manifest.json").read_text())["items"] == 10
    manifest = json.loads((folder / "manifest.json").read_text())
    (folder / "manifest.json").write_text(json.dumps({**manifest, "items": 11}))
    with pytest.raises(ValueError, match="differs"):
        install(tmp_path, missing)
