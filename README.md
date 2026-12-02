# Hệ thống gợi ý sách

Quy trình xây dựng mô hình gợi ý sách từ dữ liệu Goodreads (Popularity, ALS,
Content dựa trên TF-IDF và Hybrid), cùng ứng dụng web Readora.

Xem `model/demo_assets/README.md` để tìm bộ mô hình phục vụ demo có thể chuyển sang máy khác; mã nguồn dịch vụ mô hình nằm trong `model/`.

## Dữ liệu cho mô hình

Các cấu hình mô hình hiện đọc bảng Parquet đã xử lý trong `data/`, không cần
chạy lại bước xử lý Goodreads gốc:

- `model/configs/demo.yaml` và `model/configs/sample.yaml`: `data/samples_data`.
- `model/configs/full.yaml`: `data/full_data`.

Có thể đổi `paths.parquet` trong YAML thành đường dẫn tuyệt đối tới cùng bộ bảng
trên ổ khác hoặc môi trường đám mây. `prepare` đọc các bảng đó bằng Spark và ghi
dữ liệu dành cho mô hình vào `paths.processed`; nó không ghi đè các bảng nguồn.
Nếu thư mục chỉ chứa Git LFS pointer thay vì Parquet thật, lệnh sẽ báo lỗi trước
khi khởi động Spark. Bộ Parquet mẫu trong `data/samples_data` dùng được để kiểm
tra luồng demo; khi chạy full, cần có các tệp Parquet thật trong `data/full_data`
hoặc tại đường dẫn đã cấu hình.

```powershell
python -m books_recommender.cli prepare --config model/configs/demo.yaml
```

## Chạy trên Kaggle

Mở [notebook pipeline Kaggle](notebooks/kaggle_pipeline.ipynb) trên Kaggle, bật
Internet và chạy các cell theo thứ tự. Chế độ `sample` mặc định tự lấy code và
Parquet mẫu từ nhánh `demo-ete` ngay trên Kaggle. Nếu repo GitHub là private,
gắn Kaggle Secret `GITHUB_TOKEN` có quyền đọc repo. Chế độ `full` cần gắn bộ Parquet
thật vào Kaggle Input rồi đặt `MODE = "full"` và, nếu cần, `DATA_ROOT` trong cell
tham số. Notebook mặc định đánh giá thử 20 người dùng; đặt
`EVAL_MAX_USERS = None` khi muốn đánh giá toàn tập và đã chuẩn bị đủ thời gian,
tài nguyên. Báo cáo được lưu dưới `/kaggle/working/books-results/reports/`.

## Đánh giá offline

Bộ đánh giá xuất `recall@K`, `ndcg@K` và `catalog_coverage@K` cho các giá trị K
trong `model/configs/demo.yaml` (hiện là 5, 10 và 20). Kết quả gợi ý được so
với các tương tác tích cực đã giữ lại làm tập kiểm tra (test), ở cấp tác phẩm
(*work*, gộp các phiên bản sách). Khi mỗi người dùng chỉ có một tác phẩm trong
tập test, Recall@K bằng Hit Rate@K. Catalog Coverage@K là tỷ lệ tác phẩm trong
danh mục xuất hiện trong ít nhất một danh sách Top-K.

Để kiểm tra công thức tính các chỉ số mà không cần Docker, Spark hoặc dữ liệu Goodreads:

```powershell
python -m unittest discover -s tests -p test_topk_metrics.py -v
```

Khi đã có một lượt huấn luyện và dữ liệu đã xử lý tương ứng, có thể dùng
`--max-users` để đánh giá thử một nhóm nhỏ người dùng được chọn ổn định. Lệnh
này vẫn cần Spark, nhưng không huấn luyện lại hoặc đọc dữ liệu Goodreads gốc.
Nên dùng lượt chạy demo; lượt chạy full vẫn cần các tệp mô hình lớn đã huấn luyện:

```powershell
python -m books_recommender.cli evaluate --run-id <run_id> --max-users 20
```

Báo cáo thử được lưu tại `artifacts/<run_id>/evaluation/smoke-20/metrics.json`,
không ghi đè báo cáo đầy đủ ở `artifacts/<run_id>/metrics.json`. Chỉ dùng kết quả
tập nhỏ để kiểm tra quy trình; không trình bày chúng như chất lượng mô hình trên
toàn bộ dữ liệu.
