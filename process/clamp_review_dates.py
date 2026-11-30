"""Đặt NULL cho các cột ngày trong reviews có năm ngoài [MIN_YEAR, MAX_YEAR]. Không xóa dòng nào.

Cách dùng:
    python process/clamp_review_dates.py
    python process/clamp_review_dates.py --src full_data_clean --dst full_data_clean_v2
    python process/clamp_review_dates.py --src full_data_clean --dst full_data_clean_v2 --reviews-only

Đọc thư mục nguồn (chỉ đọc). Ghi thư mục đích: bảng reviews được ghi lại với các ngày ngoài khoảng bị đặt NULL,
các bảng khác được copy nguyên trạng (trừ khi truyền --reviews-only). Năm được tính theo UTC.

Thoát với mã 1 nếu số dòng không khớp hoặc số ngày bị đặt NULL không khớp với số đếm trước khi ghi.
"""
import argparse
import datetime
import shutil
import sys
import time
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

REPO = Path(__file__).resolve().parent.parent
MIN_YEAR = 1950
MAX_YEAR = 2026
DATE_COLUMNS = ['date_added', 'date_updated', 'started_at', 'read_at']


def _utc_bounds_us(min_year: int, max_year: int) -> tuple[int, int]:
    epoch = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
    start = datetime.datetime(min_year, 1, 1, 0, 0, 0, 0, tzinfo=datetime.timezone.utc)
    end = datetime.datetime(max_year, 12, 31, 23, 59, 59, 999999, tzinfo=datetime.timezone.utc)
    return (
        int((start - epoch).total_seconds() * 1_000_000),
        int((end - epoch).total_seconds() * 1_000_000),
    )


def _clamp_timestamp_col(arr: pa.Array, min_us: int, max_us: int) -> tuple[pa.Array, int]:
    arr_i = arr.cast(pa.int64())
    in_range = pc.and_(pc.greater_equal(arr_i, min_us), pc.less_equal(arr_i, max_us))
    out_of_range = pc.and_(pc.is_valid(arr_i), pc.invert(in_range))
    nulled = pc.sum(out_of_range).as_py() or 0
    clamped = pc.if_else(in_range, arr, pa.scalar(None, type=arr.type))
    return clamped, int(nulled)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--src', default='data/full_data', help='Thư mục nguồn, tương đối với gốc repo')
    ap.add_argument('--dst', default='data/full_data_clean', help='Thư mục đích, tương đối với gốc repo')
    ap.add_argument('--min-year', type=int, default=MIN_YEAR, help='Năm nhỏ nhất hợp lệ (mặc định: 1950)')
    ap.add_argument('--max-year', type=int, default=MAX_YEAR, help='Năm lớn nhất hợp lệ (mặc định: 2026)')
    ap.add_argument('--reviews-only', action='store_true', help='Chỉ ghi lại bảng reviews trong thư mục đích')
    args = ap.parse_args()

    src = REPO / args.src
    dst = REPO / args.dst
    if not args.reviews_only:
        if dst.exists() and any(dst.iterdir()):
            print(f'Thư mục đích đã có dữ liệu: {dst}. Hãy chọn thư mục khác hoặc dùng --reviews-only.')
            return 1
        dst.mkdir(parents=True, exist_ok=True)
        for child in sorted(src.iterdir()):
            if child.is_dir() and child.name != 'reviews':
                shutil.copytree(child, dst / child.name)
                print(f'  [COPY] {child.name}')
    else:
        dst.mkdir(parents=True, exist_ok=True)

    rev_src = src / 'reviews'
    src_files = sorted(rev_src.glob('*.parquet'))
    if not src_files:
        print(f'Không tìm thấy file parquet trong {rev_src}')
        return 1

    min_us, max_us = _utc_bounds_us(args.min_year, args.max_year)
    schema = pq.ParquetFile(src_files[0]).schema_arrow
    out_reviews_tmp = dst / ('reviews_tmp' if args.reviews_only else 'reviews')
    if out_reviews_tmp.exists():
        shutil.rmtree(out_reviews_tmp)
    out_reviews_tmp.mkdir(parents=True, exist_ok=True)

    src_rows = 0
    src_nulls = {c: 0 for c in DATE_COLUMNS}
    expected_new_nulls = {c: 0 for c in DATE_COLUMNS}

    t0 = time.time()
    for idx, src_file in enumerate(src_files):
        pf = pq.ParquetFile(src_file)
        out_path = out_reviews_tmp / src_file.name
        with pq.ParquetWriter(out_path, schema, compression='snappy') as writer:
            for batch in pf.iter_batches(batch_size=131072):
                src_rows += batch.num_rows
                arrays = []
                for name in schema.names:
                    col = batch.column(name)
                    if name in DATE_COLUMNS:
                        src_nulls[name] += col.null_count
                        clamped, new_nulled = _clamp_timestamp_col(col, min_us, max_us)
                        expected_new_nulls[name] += new_nulled
                        arrays.append(clamped)
                    else:
                        arrays.append(col)
                writer.write_batch(pa.RecordBatch.from_arrays(arrays, schema=schema))
        if (idx + 1) % 5 == 0 or (idx + 1) == len(src_files):
            print(f'  [WRITE] reviews {idx + 1}/{len(src_files)} files ({time.time() - t0:.1f}s)', flush=True)

    (out_reviews_tmp / '_SUCCESS').touch()
    print('Số ngày đặt NULL mới theo cột:', expected_new_nulls)

    # Kiểm tra đầu ra
    out_files = sorted(out_reviews_tmp.glob('*.parquet'))
    dst_rows = 0
    dst_nulls = {c: 0 for c in DATE_COLUMNS}
    dst_left = {c: 0 for c in DATE_COLUMNS}
    for out_file in out_files:
        pf = pq.ParquetFile(out_file)
        dst_rows += pf.metadata.num_rows
        for batch in pf.iter_batches(batch_size=131072, columns=DATE_COLUMNS):
            for c in DATE_COLUMNS:
                col = batch.column(c)
                dst_nulls[c] += col.null_count
                arr_i = col.cast(pa.int64())
                in_range = pc.and_(pc.greater_equal(arr_i, min_us), pc.less_equal(arr_i, max_us))
                out_of_range = pc.and_(pc.is_valid(arr_i), pc.invert(in_range))
                dst_left[c] += pc.sum(out_of_range).as_py() or 0

    ok = dst_rows == src_rows
    print(f'  Số dòng: nguồn {src_rows:,} / đích {dst_rows:,}')
    for c in DATE_COLUMNS:
        new_nulls = dst_nulls[c] - src_nulls[c]
        good = dst_left[c] == 0 and new_nulls == expected_new_nulls[c]
        ok = ok and good
        print(
            f'  [{"OK" if good else "FAIL"}] {c}: còn ngoài khoảng={dst_left[c]}, '
            f'NULL mới={new_nulls:,} (dự kiến {expected_new_nulls[c]:,})'
        )

    if ok and args.reviews_only:
        final_reviews = dst / 'reviews'
        backup_reviews = dst / 'reviews_old'
        if backup_reviews.exists():
            shutil.rmtree(backup_reviews)
        if final_reviews.exists():
            final_reviews.rename(backup_reviews)
        try:
            out_reviews_tmp.rename(final_reviews)
        except PermissionError:
            final_reviews.mkdir(parents=True, exist_ok=True)
            for p in sorted(out_reviews_tmp.iterdir()):
                shutil.move(str(p), str(final_reviews / p.name))
            shutil.rmtree(out_reviews_tmp)
        if backup_reviews.exists():
            shutil.rmtree(backup_reviews)

    print('\nHoàn tất.' if ok else '\nCó lỗi, xem các dòng FAIL phía trên.')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
