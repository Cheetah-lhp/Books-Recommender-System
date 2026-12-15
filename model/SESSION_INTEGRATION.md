# Đánh giá và tích hợp Session

## Đang dùng trên web: mỗi mô hình một chỗ, không trộn

| Bề mặt | Mô hình | Khi nào hiện |
|---|---|---|
| Feed "Dành cho bạn" (`GET /api/recommendations`) | `retrain-v2` (item–item) | Đã đăng nhập |
| Hàng "You might like" (`POST /api/recommendations/session`) | Stacking LightGBM trên Co-visitation, SASRec, SASRec+F, BERT4Rec | Có sự kiện trong 720 giờ gần nhất, kể cả khách |
| Trang chi tiết sách | Giữ nguyên (`retrain-v2` và sách cùng tag) | Luôn |

Mô hình phiên train bằng `notebooks/session_hybrid/`. Để tạo bundle phục vụ:

```bash
PYTHONPATH=model python -m books_recommender.session_hybrid.export \
  --results model/session_assets/training_results \
  --data data/processed/session_hybrid/session_data \
  --books data/full_data/books \
  --web-ids data/processed/session_hybrid/web_book_ids.txt \
  --out model/session_assets
```

`web_book_ids.txt` là danh sách `book_id` (`book_id_csv`) đang có trong database web, mỗi dòng một số.
Runtime tự hạ cấp: thiếu `ranker.txt`, `sasrec.pt` hoặc `bert4rec.pt` thì dùng Weighted động
(`mode=weighted`); thiếu `sasrec_f.pt` hoặc torch thì chỉ Co-visitation (`mode=covis_only`).

Test NDCG@10 offline của Stacking: 0,0678 (Weighted động 0,0576). Số này đo trên dữ liệu
"thêm vào kệ" đến năm 2017; sự kiện web (xem, wishlist) khác phân phối nên chưa phản ánh chất
lượng thực tế. Sự kiện phiên được giữ 180 ngày, cần ghi vào chính sách quyền riêng tư.

---

## Lịch sử: thí nghiệm trộn Session vào RRF

Thử nghiệm cũ (mô hình Session cũ) trên 92 user test đủ điều kiện cho Top 10: RRF 4/92,
Session 1/92, kết hợp 3/92. NDCG@10 của bản kết hợp thấp hơn RRF nên không bật trộn.
Notebook và mã của thử nghiệm này đã được xoá.
