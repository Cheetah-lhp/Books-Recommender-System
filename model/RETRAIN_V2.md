# Train mới trên Kaggle: hai lượt

Lượt 1: [kaggle_retrain_v2_stage1.ipynb](../notebooks/kaggle_retrain_v2_stage1.ipynb).
Lượt 2: [kaggle_retrain_v2_stage2.ipynb](../notebooks/kaggle_retrain_v2_stage2.ipynb).

## Chuẩn bị Input

Lượt 1 dùng sáu bảng Parquet thật: `books`, `works`, `authors`, `genres`,
`book_authors_map`, `interactions`. Gắn Dataset chứa các bảng này rồi đặt
`DATA_ROOT` tới thư mục cha của chúng, `FETCH_FULL_LFS=False`. Nếu chưa có Dataset
Parquet thật, giữ `DATA_ROOT=""`, `FETCH_FULL_LFS=True`: tải qua Git LFS trên
Kaggle temp. Kiểm tra cả file phải bắt đầu bằng `PAR1`; notebook dừng khi Input
chứa Git LFS pointer. Không dùng `brs-session-data`, cache RRF hoặc mô hình cũ
làm nguồn train. Không tải dữ liệu về máy local.

Bật Internet, dùng CPU, chọn Save & Run All. Không cần Docker hoặc GPU.
Chạy `MODE="sample"` trước nếu muốn kiểm tra luồng với 100 user và ALS 2 vòng;
Output sample không thay cho kết quả full. Lượt full dùng `MODE="full"`.
Giữ các tham số cohort cố định trong cả thí nghiệm.

## Thí nghiệm

- Giữ seed 42 và split per-user cũ. Giữ nguyên toàn bộ nhãn validation/test,
  gồm cả shelf-only; báo cáo thêm nhóm có target mạnh. Không lọc catalog theo
  sách test và không bỏ user không có gợi ý khỏi mẫu số.
- Train nền từ đầu: ALS rank64/alpha20/reg0.05 cùng Popularity và Content dùng
  train cũ. Đây là baseline được train lại, không lấy số liệu từ 200 user cũ.
- Train mới chỉ dùng read/review/rating>=3. Strength mới là 1, cộng 1 nếu
  rating>=4, cộng thêm 1 nếu rating=5; bỏ rating1–2 theo prepare hiện có.
  Tất cả sách đã xem từ train cũ vẫn bị loại khỏi gợi ý.
- Train bốn ALS: rank32/64 × alpha1/5, reg0.1, 15 vòng. Thêm item–item
  (30 work/user, co-occurrence>=5, top100 neighbors), Popularity mạnh và TF-IDF.
  Content giảm xuống 65.536 chiều, 200 ứng viên/tag để giới hạn tài nguyên.
- Cache 1.000 ứng viên/nguồn/user, overfetch theo số sách đã xem. Chọn trên
  1.000 user validation theo NDCG@10, sau đó Recall@10. Có lựa chọn từng nguồn
  đơn lẻ và 12 cấu hình RRF bốn nguồn; không mặc định hybrid phải thắng.
- Lượt 2 dùng 2.000 user test, bỏ qua 10.000 user đầu theo thứ tự hash seed42.
  Đây là cohort mới so với các lượt cũ chỉ xem vài trăm user. Nếu số user trong
  dữ liệu không đủ, báo cáo ghi số thực tế. Không điều chỉnh sau khi xem test.
- Báo cáo NDCG/Recall/MRR/Catalog Coverage tại 5/10/20, candidate recall từng
  nguồn và hợp nguồn. Gate yêu cầu NDCG@10 cao hơn cả ALS nền, Popularity và
  Hybrid nền; khoảng tin cậy bootstrap 95% của chênh lệch so với Hybrid nền
  cũng phải nằm trên 0. Không đảm bảo train mới sẽ tăng điểm.

Lượt baseline Hybrid dùng min-max với trọng số gốc 0.70/0.25/0.05 và cùng
1.000 ứng viên/nguồn; không phải tái tạo nguyên trạng run cũ. Không so trực tiếp
điểm ở đây với báo cáo 200 user để kết luận mức cải thiện.

## Checkpoint và tài nguyên

Mỗi cell train một mô hình rồi lưu ứng viên validation của nó. Mỗi subprocess
Spark dừng trước khi xóa thư mục temp riêng. Cột progress Spark và nhãn
START/DONE/RESUME xuất trong output, không phải phần trăm thời gian toàn notebook.
Huấn luyện đầy đủ nhiều mô hình có thể vượt một session Kaggle; không có ước
lượng thời gian chắc chắn trước khi chạy trên nguồn dữ liệu thật.

`completed/*.json` chỉ được ghi sau khi bước thành công. Nếu ngắt, lưu Output
đầy đủ, gắn lại vào Input, điền `RESUME_FROM` tới thư mục `retrain-v2`. Notebook
khôi phục đúng code SHA và bỏ qua bước hoàn tất. Bước đang chạy phải làm lại;
không có resume giữa một lần ALS.fit. Không chỉnh `experiment.json` sau khi tạo.

Notebook dừng khi Output đã >18 GiB hoặc dung lượng thực còn <6 GiB. Đây là
ngưỡng giữ checkpoint, không cam kết full luôn vừa Kaggle. Lưu checkpoint
thành Dataset/Output trước khi bỏ phiên. Cần giữ cả `base`, `strong`, `runs`,
`candidates`, `completed` và JSON; chỉ gửi reports không đủ để resume.

## Lượt 2 và xuất bundle

Chỉ gắn Output lượt 1 có `stage1_ready.json`, giữ `EXPERIMENT_INPUT=""` để tự
tìm hoặc đặt đường dẫn cụ thể nếu nhiều Output. Không cần Input raw. Code
checkout SHA của lượt 1, kiểm tra hash cấu hình được chọn. Lượt 2 chỉ cache test,
đánh giá cấu hình đã khóa và xuất model nếu gate đạt và đủ ngân sách disk.

Gửi `data_audit.json`, `validation_report.json`, `selected.json` sau lượt 1.
Sau lượt 2 gửi `test_report.json`, `deployment.json`. Bundle nếu được xuất ở
`runs/content/serving`, gồm factors từ ALS được chọn, TF-IDF, catalog, ID mapping
và item neighbors khi cần. Manifest chỉ rõ run, nguồn train và trọng số đã chọn.
Runtime nhận `experiment_rrf` từ manifest; không dùng trọng số RRF demo cũ.

Bundle gồm catalog full và có thể cần nhiều RAM hơn máy demo. Chưa tự ghi đè
`remote-demo` hoặc deploy. Live web sử dụng ALS fold-in và cosine retrieval,
còn offline dùng user factors và candidate index; cần đo thêm live/fold-in
trước khi tuyên bố điểm offline là chất lượng web. Nếu gate không đạt hoặc
disk không đủ, `deployment.json` ghi lý do và không thay mô hình web.
