"""Generate the two portable Kaggle experiment notebooks."""

from pathlib import Path

import nbformat as nb

SETUP = """from pathlib import Path
import os, sys, json, shutil, subprocess, time, re, hashlib

MODE = "full"                 # Đổi "sample" để kiểm tra toàn luồng trước.
DATA_ROOT = ""                # Thư mục chứa 6 bảng Parquet thật, nếu đã gắn Dataset.
FETCH_FULL_LFS = True          # Tự lấy raw Parquet trên Kaggle khi DATA_ROOT trống.
RESUME_FROM = ""              # Lượt 1: thư mục experiment từ Output trước nếu cần resume.
EXPERIMENT_INPUT = ""         # Lượt 2: để trống để tự tìm đúng một experiment trong Input.
REPO_URL = "https://github.com/Cheetah-lhp/Books-Recommender-System.git"
REPO_REF = "demo-ete"
VALIDATION_USERS = 1000
TEST_USERS = 2000
TEST_OFFSET = 10000           # Bỏ qua các user test đã xem ở các lượt trước.
CANDIDATES = 1000
assert MODE in {"full", "sample"}
assert Path("/kaggle/working").is_dir()
SCRATCH = Path("/kaggle/temp/retrain-v2")
CODE = SCRATCH / "code"
ROOT = Path("/kaggle/working/retrain-v2")
SCRATCH.mkdir(parents=True, exist_ok=True)
ROOT.mkdir(parents=True, exist_ok=True)
def discover():
    found = list(Path("/kaggle/input").rglob("experiment.json"))
    if len(found) != 1:
        raise FileNotFoundError(f"Gắn đúng một Output lượt 1 có experiment.json; tìm thấy {found}")
    return found[0].parent
if STAGE == 2:
    source = Path(EXPERIMENT_INPUT) if EXPERIMENT_INPUT else discover()
    for name in ("stage1_ready.json", "selected.json", "validation_report.json"):
        assert (source / name).is_file(), f"Output lượt 1 thiếu {name}: {source}"
    REPO_REF = json.loads((source / "experiment.json").read_text())["code_sha"]
    RESUME_FROM = str(source)
elif RESUME_FROM:
    REPO_REF = json.loads((Path(RESUME_FROM) / "experiment.json").read_text())["code_sha"]
if RESUME_FROM and not (ROOT / "experiment.json").is_file():
    size = sum(p.stat().st_size for p in Path(RESUME_FROM).rglob("*") if p.is_file())
    assert shutil.disk_usage(ROOT).free > size + 6 * 2**30, "Không đủ disk để restore experiment"
    shutil.copytree(RESUME_FROM, ROOT, dirs_exist_ok=True)
env = {**os.environ, "GIT_LFS_SKIP_SMUDGE": "1", "GIT_TERMINAL_PROMPT": "0"}
if not (CODE / ".git").is_dir():
    subprocess.run(["git", "clone", "--filter=blob:none", "--sparse", "--no-checkout",
                    REPO_URL, str(CODE)], env=env, check=True)
subprocess.run(["git", "-C", str(CODE), "fetch", "origin", REPO_REF], env=env, check=True)
subprocess.run(["git", "-C", str(CODE), "checkout", "--detach", "FETCH_HEAD"], env=env, check=True)
subprocess.run(["git", "-C", str(CODE), "sparse-checkout", "set", "model/books_recommender",
                "model/configs", "tests"], env=env, check=True)
CODE_SHA = subprocess.check_output(["git", "-C", str(CODE), "rev-parse", "HEAD"], text=True).strip()
print("Stage", STAGE, "| code", CODE_SHA, "| free GiB", round(shutil.disk_usage(ROOT).free/2**30, 1))
"""
INSTALL = """java = subprocess.run(["java", "-version"], capture_output=True, text=True) if shutil.which("java") else None
version = re.search(r'version "(\\d+)', (java.stderr + java.stdout) if java else "")
if not version or int(version.group(1)) < 17:
    subprocess.run(["apt-get", "update", "-qq"], check=True)
    subprocess.run(["apt-get", "install", "-y", "-qq", "openjdk-21-jre-headless"], check=True)
    os.environ["JAVA_HOME"] = "/usr/lib/jvm/java-21-openjdk-amd64"
# Giữ numpy/pandas/pyarrow do Kaggle cấp, tránh downgrade gây xung đột môi trường.
subprocess.run([sys.executable, "-m", "pip", "install", "--no-cache-dir", "pyspark==4.0.1", "PyYAML>=6,<7"], check=True)
sys.path.insert(0, str(CODE / "model"))
import numpy, pyarrow, yaml
from books_recommender.retraining import SOURCES, TRIALS
print("numpy", numpy.__version__, "pyarrow", pyarrow.__version__, "sources", SOURCES)
PIPE_ENV = {**os.environ, "PYTHONPATH": str(CODE / "model"),
            "PYSPARK_PYTHON": sys.executable, "SPARK_LOCAL_DIRS": str(SCRATCH / "spark"),
            "PYSPARK_SUBMIT_ARGS": "--driver-memory 8g --conf spark.ui.showConsoleProgress=true pyspark-shell"}
def run(command, name=None, split="validation"):
    out_gib = sum(p.stat().st_size for p in ROOT.rglob("*") if p.is_file())/2**30
    if out_gib > 18 or shutil.disk_usage(ROOT).free < 6*2**30:
        raise RuntimeError(f"Dừng giữ checkpoint: Output={out_gib:.1f} GiB hoặc disk free <6 GiB. Save Output trước khi tiếp tục.")
    args = [sys.executable, "-u", "-m", "books_recommender.retraining", command,
            "--root", str(ROOT), "--split", split]
    if name:
        args += ["--name", name]
    started = time.monotonic()
    print("RUN", command, name or "", split, flush=True)
    try:
        subprocess.run(args, cwd=CODE, env=PIPE_ENV, check=True)
    finally:
        # Chỉ xóa temp riêng sau khi subprocess đã dừng; không xóa model/checkpoint hoàn tất.
        for folder in (SCRATCH / "spark", Path("/kaggle/temp/retrain-checkpoints")):
            if folder.exists():
                shutil.rmtree(folder)
        print("Elapsed minutes:", round((time.monotonic()-started)/60, 1), flush=True)
"""
DATA = """if not (ROOT / "experiment.json").is_file():
    tables = ("books", "works", "authors", "genres", "book_authors_map", "interactions")
    def table_root(p):
        return all(any((p/t).glob("*.parquet")) for t in tables)
    def real_root(p):
        if not table_root(p):
            return False
        for t in tables:
            for part in (p/t).glob("*.parquet"):
                with part.open("rb") as f:
                    if f.read(4) != b"PAR1":
                        return False
        return True
    if DATA_ROOT:
        raw = Path(DATA_ROOT)
    elif MODE == "sample":
        subprocess.run(["git", "-C", str(CODE), "sparse-checkout", "add", "data/samples_data"], env=env, check=True)
        raw = CODE / "data/samples_data"
    else:
        found = sorted({p.parent for p in Path("/kaggle/input").rglob("books") if p.is_dir() and real_root(p.parent)})
        raw = found[0] if len(found) == 1 else None
        if raw is None:
            assert FETCH_FULL_LFS, "Không thấy đúng 1 bộ Parquet: đặt DATA_ROOT hoặc FETCH_FULL_LFS=True"
            if not shutil.which("git-lfs"):
                subprocess.run(["apt-get", "update", "-qq"], check=True)
                subprocess.run(["apt-get", "install", "-y", "-qq", "git-lfs"], check=True)
            subprocess.run(["git", "-C", str(CODE), "sparse-checkout", "add", *(f"data/full_data/{t}" for t in tables)], env=env, check=True)
            raw = CODE / "data/full_data"
    assert table_root(raw), f"Thiếu bảng trong {raw}"
    pointers = [p for t in tables for p in (raw/t).glob("*.parquet") if p.open("rb").read(4) != b"PAR1"]
    if pointers and str(raw).startswith(str(CODE)):
        if not shutil.which("git-lfs"):
            subprocess.run(["apt-get", "update", "-qq"], check=True)
            subprocess.run(["apt-get", "install", "-y", "-qq", "git-lfs"], check=True)
        pattern = "data/samples_data/*" if MODE == "sample" else ",".join(f"data/full_data/{t}/*" for t in tables)
        subprocess.run(["git", "-C", str(CODE), "lfs", "pull", "-I", pattern, "-X", ""], env=env, check=True)
    for t in tables:
        for p in (raw/t).glob("*.parquet"):
            with p.open("rb") as f:
                assert f.read(4) == b"PAR1", f"Git LFS pointer hoặc file hỏng: {p}. Cần Parquet thật."
    from books_recommender.config import load_config
    cfg = load_config(CODE / "model/configs/full.yaml")
    cfg["mode"] = MODE
    cfg["data"]["sample_users"] = 100 if MODE == "sample" else None
    cfg["paths"]["parquet"] = str(raw)
    cfg["spark"].update(master="local[4]", driver_memory="8g", shuffle_partitions=64)
    cfg["models"]["als"]["max_iter"] = 2 if MODE == "sample" else 15
    cfg["models"]["content"].update(num_features=65536, candidates_per_tag=200, max_history=50)
    cfg["models"]["popularity"]["top_n"] = 20000
    cfg["models"]["item_item"].update(max_history=30, min_cooccurrence=5, top_n=100)
    spec = {"version": 1, "code_sha": CODE_SHA, "config": cfg,
            "validation_users": 50 if MODE == "sample" else VALIDATION_USERS,
            "test_users": 50 if MODE == "sample" else TEST_USERS,
            "test_offset": 0 if MODE == "sample" else TEST_OFFSET,
            "candidates": 100 if MODE == "sample" else CANDIDATES}
    (ROOT / "experiment.json").write_text(json.dumps(spec, indent=2), encoding="utf-8")
print(json.loads((ROOT / "experiment.json").read_text()))
run("prepare")
print((ROOT / "data_audit.json").read_text())
"""


def main():
    for stage in (1, 2):
        intro = f"""# Retrain V2 — lượt {stage}

Chọn **Save & Run All**, Internet ON, CPU. Không cần Docker/GPU. Lượt 1 full có thể kéo dài nhiều giờ và có thể vượt giới hạn session; checkpoint lưu sau mỗi mô hình/nguồn ứng viên. Lượt 2 không train lại.

Lượt 1: Input tùy chọn Dataset chứa Parquet thật (books, works, authors, genres, book_authors_map, interactions). Nếu không gắn, notebook lấy bằng Git LFS vào Kaggle temp. **Không dùng brs-session-data hoặc Output RRF cũ** làm dữ liệu train.

Lượt 2: chỉ gắn Output đầy đủ của **lượt 1 mới** có `retrain-v2/stage1_ready.json`. Không cần raw data. Code tự checkout đúng SHA lượt 1. Không đổi cấu hình sau validation. MODE=sample dùng kiểm tra luồng, không phải kết quả full.

Output phải nằm ở `/kaggle/working/retrain-v2`. Nếu dừng vì giới hạn tài nguyên, lưu Output hiện tại trước khi tắt session rồi gắn lại làm Input và điền RESUME_FROM ở lượt 1. Resume theo mô hình/nguồn đã xong, không tiếp tục giữa một lần ALS.fit.
"""
        cells = [
            nb.v4.new_markdown_cell(intro),
            nb.v4.new_code_cell(f"STAGE = {stage}\n" + SETUP),
            nb.v4.new_code_cell(INSTALL),
        ]
        if stage == 1:
            cells += [nb.v4.new_code_cell(DATA)]
            for name in (
                "baseline",
                "base_popularity",
                "base_content",
                "popularity",
                "item_item",
                "content",
                "als32a1",
                "als32a5",
                "als64a1",
                "als64a5",
            ):
                cells += [nb.v4.new_code_cell(f'run("train", "{name}")\nrun("cache", "{name}")')]
            cells += [
                nb.v4.new_code_cell(
                    'run("report")\nrequired = ["experiment.json", "data_audit.json", "selected.json", "validation_report.json"]\nfor name in required:\n    assert (ROOT/name).is_file(), name\nfor source in SOURCES:\n    assert (ROOT/"completed"/f"train_{source}.json").is_file(), source\n    assert (ROOT/"candidates/validation"/source/"_SUCCESS").is_file(), source\n(ROOT/"stage1_ready.json").write_text(json.dumps({"code_sha": CODE_SHA, "selected_sha256": hashlib.sha256((ROOT/"selected.json").read_bytes()).hexdigest()}))\nprint("STAGE 1 READY", ROOT)\nprint((ROOT/"selected.json").read_text())'
                )
            ]
        else:
            cells += [
                nb.v4.new_code_cell(
                    'ready = json.loads((ROOT/"stage1_ready.json").read_text())\nassert ready["selected_sha256"] == hashlib.sha256((ROOT/"selected.json").read_bytes()).hexdigest(), "Selected đã bị thay đổi"\nprint("Frozen selection:", (ROOT/"selected.json").read_text())'
                )
            ]
            for name in (
                "baseline",
                "base_popularity",
                "base_content",
                "popularity",
                "item_item",
                "content",
                "als32a1",
                "als32a5",
                "als64a1",
                "als64a5",
            ):
                cells += [nb.v4.new_code_cell(f'run("cache", "{name}", split="test")')]
            cells += [
                nb.v4.new_code_cell('run("report", split="test")'),
                nb.v4.new_code_cell(
                    'run("export", split="test")\nfor name in ("test_report.json", "deployment.json"):\n    assert (ROOT/name).is_file(), name\n    print(name, (ROOT/name).read_text())\nprint("OUTPUT READY:", ROOT)'
                ),
            ]
        notebook = nb.v4.new_notebook(
            cells=cells,
            metadata={
                "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"}
            },
        )
        nb.validate(notebook)
        for cell in cells:
            if cell.cell_type == "code":
                compile(cell.source, "notebook", "exec")
        nb.write(notebook, Path("notebooks") / f"kaggle_retrain_v2_stage{stage}.ipynb")


if __name__ == "__main__":
    main()
