# Chạy web với Item–item full

Gửi file `retrain-v2-serving.tar.gz` qua Drive/OneDrive hoặc ổ USB cho người chạy
demo. File mô hình không nằm trong Git. Sau khi pull nhánh `demo-ete`, đặt nó ở:

```text
Books-Recommender-System/
  model/deployment_assets/retrain-v2-serving.tar.gz
```

Nếu đã giải nén sẵn thì đặt thư mục ở `model/deployment_assets/retrain-serving/serving/`
(trong đó có `manifest.json` và 5 thư mục Parquet), không cần nén lại. Khi có cả hai,
file `.tar.gz` được ưu tiên. Không đổi bundle `remote-demo`.
Code chỉ giải nén ở lần chạy đầu vào Docker volume `recommender_artifacts`,
kiểm tra manifest và Parquet, lưu SHA256 để các lượt sau tái sử dụng đúng file.
File trong thư mục này bị Git và Docker build context bỏ qua; được mount chỉ đọc.

1. `git switch demo-ete` rồi `git pull --ff-only origin demo-ete`.
2. Đặt file đúng vị trí trên. Dùng `.env` MySQL cloud đang hoạt động của nhóm.
   Thêm/sửa `MODEL_RUN_ID=retrain-v2` và `MODEL_WORKERS=1` trong `.env`.
   Giữ cấu hình Session hiện có nếu dùng hàng Session riêng.
3. Bật Docker Desktop. Windows chạy `start.bat`, Linux/macOS chạy `bash start.sh`.
   Hoặc chạy `docker compose up -d --build --wait redis recommender backend frontend nginx`.
4. Mở `http://localhost:8090`. Kiểm tra `http://localhost:8001/health`:
   `run_id=retrain-v2`, `ranking=experiment_rrf`,
   `selected_model={"item_item":1.0}`, `catalog_items=885893`.

Trong repo cũ đã có `.env`, phải sửa chính file đó; `.env.example` không tự
ghi đè cấu hình cũ. Model mặc định mới cũng là `retrain-v2` nếu chưa đặt biến.
Đường dẫn tương đối theo repo, không phụ thuộc máy của người viết code.

Warm user có sách ánh xạ được và có hàng xóm dùng item–item. Cold start hoặc
không có hàng xóm dùng Content/Popularity. Session vẫn là hàng riêng; không
trộn vào item–item. Mô hình full có 885.893 work, nhưng web chỉ hiển thị sách
có trong catalog database của nhóm. Kết quả ít hơn Top K có thể do catalog
thiếu sách/edition; không được coi catalog full của model là dữ liệu web full.

Lần đầu giải nén/nạp model có thể mất vài phút. Chỉ dùng một worker: RAM thực
có thể lớn hơn nhiều so với file nén 0,712 GiB. Theo dõi `docker stats` và
`docker compose logs -f recommender`; máy cần đủ RAM/disk thực tế. Không train
hay tải full interaction data để demo. Code đọc neighbors theo batch để tránh
tạo danh sách Python khổng lồ khi nạp.

Nếu thiếu/hỏng file hoặc manifest sai, model dừng và log ghi lý do; không
âm thầm quay về model cũ. Để chạy lại demo nhỏ có chủ đích, đặt
`MODEL_RUN_ID=remote-demo` trong `.env`, rồi chạy lại lệnh Docker.
Không xóa volume database hoặc toàn bộ Docker để đổi model.

Trước khi báo demo thành công, thử một tài khoản mới và một tài khoản đã
đánh giá/thêm sách; mở trang sách và kiểm tra hàng Session nếu có bundle
Session. Gửi lại JSON `/health`, ảnh gợi ý và log lỗi nếu phát sinh.
