# Đánh giá và tích hợp Session

Mở [notebook Kaggle đánh giá chung](../notebooks/kaggle_session_rrf_joint.ipynb).
Notebook dùng cache ứng viên RRF đã có và dữ liệu Session gọn; không đọc
`full_data`, không chạy Spark và không train lại ALS/Content.

## Kaggle Input

Gắn đủ bốn nguồn:

1. [`brs-code`](https://www.kaggle.com/datasets/nguyentohoai/brs-code/data).
2. [`brs-session-data`](https://www.kaggle.com/datasets/nguyentohoai/brs-session-data/data).
3. [Output RRF đúng version](https://www.kaggle.com/code/bottom113/notebook3996781a3e/output?scriptVersionId=379506020):
   cần `validation-500`, `fresh-test-200-after-200`, `selected_rrf.json`.
4. [Output Session version 2](https://www.kaggle.com/code/nguyentohoai/davis-tccl/output?scriptVersionId=377751365):
   cần `artifacts/bundle/manifest.json` và `sasrec.pt`.

Kaggle có thể gắn Output của version mới nhất thay vì version trong URL.
Cell kiểm tra Input sẽ dừng nếu thiếu bundle hoặc sai run ID `session-20261203-215234`.
Hai Dataset `brs-*` không chứa cache RRF. Input RRF phải có `spec.json`,
`selected_rrf.json` cùng các thư mục ứng viên `als`, `content`, `popularity`
cho cả validation và test. Notebook tìm cache theo nội dung `spec.json`
để không phụ thuộc tên thư mục Kaggle gắn vào.
Khi không thể gắn Output Session, đặt `TRAIN_SESSION_IF_MISSING=True` để notebook
train lại từ hai Dataset đầu; bước này có thể mất khoảng hai giờ. Mặc định là
`False` để tránh chạy lại ngoài ý muốn. Bật Internet để notebook lấy package
trên nhánh `demo-ete`. Chọn **Save & Run All** để giữ hai file kết quả trong Output.

## Kết quả và giới hạn

- `session_joint_report.json`: số user của từng cohort, kiểm tra ánh xạ,
  NDCG@10, Hit Rate@10 và tỷ lệ có gợi ý của RRF hiện tại so với bản hợp nhất.
- `session_gate.json`: trọng số Session chọn trên validation và các điều kiện
  bật: cùng cohort, kiểm tra không lộ sách test, tối thiểu 30 user test đủ điều kiện,
  NDCG@10 tăng và tỷ lệ phục vụ không giảm.

Notebook dùng positive test của **RRF cũ** để đo cả hai mô hình. Nó chỉ lấy
lịch sử train của Session, loại user mà sách đích từng xuất hiện trong dữ liệu
Session của chính họ, và xác nhận RRF tái tạo đúng báo cáo cũ. Đây là phép đo
gợi ý chung; không thay cho báo cáo dự đoán sách tiếp theo theo thời gian của
Session. Cohort test RRF này đã được xem ở thí nghiệm trước, nên kết quả tích hợp
là bằng chứng triển khai nhanh; để công bố kết luận mạnh cần một cohort mới.

## Trạng thái trên web

Thí nghiệm chung cho 92 user test đủ điều kiện: RRF 4/92, Session 1/92,
kết hợp 3/92 tại Top 10. `session_gate.json` ghi `enabled=false` vì NDCG@10
của bản kết hợp thấp hơn RRF. Vì vậy web **không trộn Session vào đường gợi ý
chính**. Bản `main` có endpoint `/session/recommend` và hàng gợi ý Session
riêng; chúng phục vụ trường hợp sách tiếp theo theo thời gian.

Web demo dùng bundle `remote-demo`, khác run full
`kaggle-full-20261204T002229Z` của thí nghiệm. Đường chính dùng RRF cho user
có lịch sử, nhưng số liệu offline full không mô tả chính xác bundle demo.
