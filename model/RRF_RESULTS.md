# Kết quả RRF offline — 2026-12-08

Run Kaggle: `kaggle-full-20261204T002229Z`. Mô hình ALS, Content và Popularity
đã train được giữ nguyên. RRF chỉ thay bước hợp nhất thứ hạng của các ứng viên.
Notebook và CLI nằm trong commit `718ca06` trên nhánh `demo-ete`.

## Chọn trên validation

500 user, mỗi user có một positive giữ lại. Cấu hình được chọn theo NDCG@10:
`rank_constant=60`, trọng số `ALS=0.35`, `Content=0.25`, `Popularity=0.40`.

| Phương án | Trúng Top 10 | NDCG@10 |
| --- | ---: | ---: |
| Popularity | 17/500 | 0.0233 |
| Hybrid min-max đã chọn trước | 26/500 | 0.0303 |
| RRF đã chọn | 24/500 | 0.0283 |

## Kiểm tra trên nhóm test mới

Nhóm gồm 200 user tiếp theo sau 200 user test đã xem trước đó
(`user_offset=200`). Cả ba phương án được đánh giá trên cùng nhóm và cùng tập
ứng viên. Sách đúng có trong hợp các nguồn ứng viên của 70/200 user.

| Phương án | Trúng Top 10 | NDCG@10 | Catalog Coverage@10 |
| --- | ---: | ---: | ---: |
| Popularity | 6/200 | 0.0133 | 0.0047% (~42 works) |
| Hybrid min-max trước đó | 6/200 | 0.0194 | 0.0902% (~799 works) |
| RRF | **10/200** | **0.0247** | 0.0340% (~301 works) |

RRF có kết quả Top 10 tốt nhất trên nhóm test mới và độ phủ catalog cao hơn
Popularity. Chênh lệch bốn lượt trúng trên 200 user là tín hiệu tích cực, chưa
đủ để bảo đảm hiệu quả trên mọi người dùng. Đây là kết quả offline, không phải
kết quả của frontend.

## Trạng thái tích hợp

- Code thí nghiệm, CLI, notebook và báo cáo đã có trên `demo-ete`.
- Web demo dùng RRF để hợp nhất ALS, Content và Popularity cho người dùng có
  lịch sử; cold start vẫn dùng đường weighted. Có thể đặt `ML_RANKER=weighted`
  trong `.env` để quay lại cách xếp hạng trước đó.
- Bundle web `remote-demo` chỉ có khoảng 10 nghìn tác phẩm, khác run full Kaggle
  đã dùng chọn trọng số. Các số liệu 10/200 ở trên **không phải** kết quả của
  bundle web; cần đánh giá riêng nếu muốn khẳng định chất lượng trên demo.
- Session trên `main` là hàng gợi ý riêng. Gate kết hợp RRF + Session trên 92
  user test chưa đạt, nên chưa trộn Session vào đường gợi ý chính.
- Dữ liệu, model artifacts và cache Kaggle không được commit vào Git.

Nguồn số liệu: `rrf_validation_report.json` và `rrf_fresh_test_report.json`
trong Output của notebook `notebooks/kaggle_rrf_experiment.ipynb`; các file JSON
được giữ ở Kaggle. Spark full chạy trên Kaggle; local không chạy lại tập dữ liệu lớn.
