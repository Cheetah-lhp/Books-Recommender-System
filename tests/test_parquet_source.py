"""Check processed-data source validation without Spark or a full dataset."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "model"))

from books_recommender.data.prepare import validate_raw_files  # noqa: E402


TABLES = ("books", "works", "authors", "genres", "book_authors_map", "interactions")


class ParquetSourceTests(unittest.TestCase):
    def test_full_source_resolves_all_required_tables(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in TABLES:
                table = root / name
                table.mkdir()
                (table / "part-0.parquet").write_bytes(b"PAR1" + b"\0" * 8 + b"PAR1")
            config = {
                "data": {"source": "parquet_tables", "split_strategy": "per_user"},
                "paths": {"parquet": str(root)},
            }
            self.assertEqual(set(validate_raw_files(config)), set(TABLES))

    def test_lfs_pointer_fails_before_spark_reads_it(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in TABLES:
                table = root / name
                table.mkdir()
                (table / "part-0.parquet").write_bytes(b"PAR1" + b"\0" * 8 + b"PAR1")
            (root / "books" / "part-0.parquet").write_text(
                "version https://git-lfs.github.com/spec/v1\n"
                "oid sha256:abc\nsize 123456\n",
                encoding="ascii",
            )
            config = {
                "data": {"source": "parquet_tables", "split_strategy": "per_user"},
                "paths": {"parquet": str(root)},
            }
            with self.assertRaisesRegex(FileNotFoundError, "Git LFS pointer"):
                validate_raw_files(config)

    def test_temporal_split_requires_reviews(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in TABLES:
                table = root / name
                table.mkdir()
                (table / "part-0.parquet").write_bytes(b"PAR1" + b"\0" * 8 + b"PAR1")
            config = {
                "data": {"source": "parquet_tables", "split_strategy": "temporal_reviews"},
                "paths": {"parquet": str(root)},
            }
            with self.assertRaisesRegex(FileNotFoundError, "reviews"):
                validate_raw_files(config)

    def test_legacy_sample_source_still_uses_samples_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in TABLES:
                table = root / name
                table.mkdir()
                (table / "part-0.parquet").write_bytes(b"PAR1" + b"\0" * 8 + b"PAR1")
            config = {
                "data": {"source": "sample_parquet", "split_strategy": "per_user"},
                "paths": {"samples": str(root)},
            }
            self.assertEqual(set(validate_raw_files(config)), set(TABLES))


if __name__ == "__main__":
    unittest.main()
