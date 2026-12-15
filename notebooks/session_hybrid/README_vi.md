# Gợi ý theo phiên: Co-occurrence (α) + SASRec / BERT4Rec + các chiến lược lai

Thư mục gồm 2 notebook:

| Notebook | Chạy ở đâu | Thời gian | Việc làm |
|---|---|---|---|
| `01_feature_engineering.ipynb` | **Máy local** (CPU, RAM ≥ 12GB) | ~5 phút | Đọc `data/full_data`, làm sạch, gộp edition → work, k-core, chia leave-one-out, sinh đặc trưng item. Ghi ra `session_data/` (~75MB) |
| `02_train_and_evaluate.ipynb` | **Kaggle GPU** (T4) | ~5–7 giờ (cấu hình mặc định) | Co-occurrence, SASRec, SASRec+F, BERT4Rec, 9 chiến lược lai, đánh giá P/R/NDCG/MAP/MRR@{5,10,20} |

---

## Bước 1: Tạo dữ liệu ở máy local

```bash
cd Books-Recommender-System
pip install pandas pyarrow numpy jupyter
jupyter notebook notebooks/session_hybrid/01_feature_engineering.ipynb
```

Bấm **Run All**. Notebook đọc `../../data/full_data` (sửa `DATA_DIR` ở ô đầu tiên nếu dữ liệu nằm chỗ khác) và ghi ra:

```
data/processed/session_hybrid/session_data/
├── events.parquet      # user_idx, item_idx, ts, rating, split (0=train, 1=val, 2=test)
├── item_meta.parquet   # item_idx → work_id, best_book_id, title, author/series/genre idx, popularity…
├── user_map.parquet    # user_idx → user_id gốc
└── stats.json          # thống kê dữ liệu
```

Với `full_data` đầy đủ, sau 5-core còn 308.008 item (work), 249.391 user và 12.624.292 sự kiện (xem `stats.json`).

> Muốn chạy thử nhanh thì đặt `SAMPLE_USERS = 50_000` trong `CFG`. Thiếu RAM GPU khi train thì đặt `MAX_ITEMS = 150_000`.

## Bước 2: Upload lên Kaggle Dataset

**Cách 1: giao diện web**
1. Vào <https://www.kaggle.com/datasets>, chọn **+ New Dataset**.
2. Kéo thả 4 file trong `session_data/` (hoặc nén thư mục thành `session_data.zip` rồi kéo thả file zip).
3. Đặt tên, ví dụ `goodreads-session-data`, để chế độ **Private**, rồi bấm **Create**.

**Cách 2: Kaggle CLI**
```bash
pip install kaggle          # cần file ~/.kaggle/kaggle.json (Kaggle → Settings → API → Create New Token)
cd data/processed/session_hybrid/session_data
kaggle datasets init -p .   # sửa "title" và "id" (vd. <username>/goodreads-session-data) trong dataset-metadata.json
kaggle datasets create -p . # lần đầu
kaggle datasets version -p . -m "update"   # các lần sau
```

## Bước 3: Train trên Kaggle

1. Kaggle → **Code → New Notebook → File → Import Notebook**, chọn `02_train_and_evaluate.ipynb`.
2. Panel bên phải:
   - **Add Input** → tìm dataset vừa tạo → **Add**. Notebook tự tìm `events.parquet` trong `/kaggle/input/`.
   - **Session options → Accelerator**: chọn **GPU T4 x2** (notebook dùng 1 GPU; tránh P100 vì bản PyTorch mới có thể không hỗ trợ).
   - **Internet**: không bắt buộc, vì Kaggle đã có sẵn `torch`, `scipy`, `lightgbm`.
3. **Chạy thử**: ở ô `CFG`, đặt `SMOKE=True` rồi bấm Run All (~5–10 phút) để chắc chắn toàn bộ pipeline chạy hết.
4. **Chạy thật**: đặt lại `SMOKE=False`, bấm **Save Version → Save & Run All (Commit)**. Kaggle chạy nền tối đa 12 giờ,
   bạn có thể tắt trình duyệt.
5. Khi xong, mở version đó → tab **Output** để tải về:

| File | Nội dung |
|---|---|
| `results_table.csv`, `metrics_final.json` | Toàn bộ độ đo val/test cho mọi mô hình |
| `best_config.json` | α, gap, β, L, N… tốt nhất (chọn trên val) |
| `covis_topk.parquet` | Bảng Top-K láng giềng item-to-item (`item_idx, neighbor_idx, sim`) để serving |
| `sasrec.pt`, `sasrec_f.pt`, `bert4rec.pt` | Checkpoint PyTorch |
| `*_history.csv` | Loss và val NDCG@10 theo từng epoch |
| `lgbm_ranker.txt` | Mô hình LightGBM stacking |
| `breakdown_ndcg10.png` | NDCG@10 theo độ dài lịch sử và theo độ phổ biến của target |

**Chạy lại mà không train lại**: tạo notebook mới hoặc version mới, **Add Input → Notebook Output** của version trước.
Khi `RETRAIN=False`, notebook tự tìm `sasrec.pt`, `sasrec_f.pt`, `bert4rec.pt` trong `/kaggle/input` và bỏ qua bước train.

### Thời gian và tài nguyên (cấu hình mặc định)

| Phần | Thời gian ước tính trên T4 |
|---|---|
| Co-occurrence (4 gap × 5 α × 2 decay, trên 20k user val) | 15–30 phút |
| SASRec, SASRec+F | ≤ 60 phút mỗi mô hình (`time_budget_min`) |
| BERT4Rec | ≤ 150 phút |
| Pool ứng viên, lai, LightGBM, đánh giá trên 50k user | 20–40 phút |

Nếu sắp hết 12 giờ:
- giảm `EVAL_USERS` (ví dụ 20_000), `COVIS_GAPS_H`, hoặc `time_budget_min`;
- bỏ bớt mô hình trong `TRAIN_MODELS`.

Nếu hết RAM GPU:
- giảm `BATCH` hoặc `N_NEG`.

---

## Phương pháp

### Dữ liệu và feature engineering (notebook 01)
- **Sự kiện** chỉ lấy từ `reviews`, vì đây là bảng duy nhất có timestamp. `interactions` (216 triệu dòng) không có thời gian nên không thể
  đưa vào chuỗi; ta chỉ dùng nó để đếm độ phổ biến toàn cục của item (`log_pop_interactions`, một feature của reranker).
  Feature này tính trên toàn bộ thời gian nên có thể rò rỉ dữ liệu nhẹ.
- Thời điểm sự kiện = `date_added`, tức lúc thêm sách vào kệ, **không phải** lúc viết review.
- Mọi bản ghi là một tương tác dương như nhau (giữ mọi rating, không phân loại hành vi). Chỉ bỏ *bulk import* (> 20 sự kiện/phút/user).
- **Gộp edition về `work_id`**: 1,2 triệu `book_id` thành 0,8 triệu work. Dữ liệu bớt thưa, và các ấn bản khác nhau của cùng một cuốn
  không còn bị coi là các item khác nhau. Khi serve thì map ngược qua `item_meta.best_book_id`.
- **5-core lặp** (user ≥ 5, item ≥ 5), giữ toàn bộ item.
- **Leave-one-out theo thời gian**: item cuối là test, item kế cuối là val.
- **Đặc trưng item**:
  - tác giả chính (tác giả có ≥ 2 item);
  - series: gộp theo **tên** series, vì `series_id` của Goodreads gần như riêng cho từng sách;
  - thể loại top-1 (10 nhóm);
  - năm xuất bản, số lượt rating, rating trung bình, số ấn bản;
  - độ phổ biến trong train.

### Mô hình (notebook 02)
| Mô hình | Tham khảo | Ghi chú |
|---|---|---|
| **Co-occurrence** | công thức trong tài liệu | Sim(u,v) = freq(uv) / (freq(u)^α · freq(v)); phiên được cắt theo gap thời gian; chỉ đếm trên dữ liệu train; Top-K = 100; khi serve, Score(i) = Σ_c Sim(i,c) trên n item gần nhất |
| **SASRec** | Kang & McAuley, ICDM'18; `pmixer/SASRec.pytorch` | Transformer nhân quả, pre-LN. Loss CE, dùng sampled softmax + logQ khi vocab > 60k (Klenitskiy & Vasilev, RecSys'23) |
| **SASRec+F** | Feature combination (lai khối) | embedding item + tác giả + series + thể loại |
| **BERT4Rec** | Sun et al., CIKM'19; repo `BERT4Rec/` | Transformer hai chiều, Cloze masking, mask_prob 0.4. Train lâu hơn (Petrov & Macdonald, RecSys'22) |

Repo `SASRec/` và `BERT4Rec/` gốc dùng TensorFlow 1.12 + Python 2 nên không chạy được trên Kaggle. Notebook viết lại bằng PyTorch
nhưng giữ đúng kiến trúc gốc:
- embedding × √d, positional embedding học được, LayerNorm trước attention, FFN có residual;
- BERT4Rec: post-LN, GELU, đầu ra transform + bias, `[MASK]` được thêm vào cuối khi suy luận.

### Khác biệt so với bài báo gốc (chủ ý)
| Điểm | Bản gốc | Notebook |
|---|---|---|
| Loss của SASRec | BCE, 1 negative | cross-entropy (đặt `loss="bce"` để giống gốc) |
| Softmax | toàn bộ item | sampled softmax + logQ vì vocab lớn |
| Siêu tham số | d=50/64, dropout 0.5 | d=128, 2 head, dropout 0.2 |
| `mask_prob` BERT4Rec | 0.2–0.6 tuỳ dataset | 0.4 |
| Learning rate BERT4Rec | 1e-4, giảm về 0 | 1e-3, giảm còn 10% |
| Dữ liệu train BERT4Rec | gồm cả item val | không gồm item val (dùng val để chọn tham số) |
| Đánh giá | 100 negative lấy mẫu | xếp hạng toàn bộ item |
| Tiền xử lý | 5-core | thêm: bỏ bulk import, gộp edition |

### Các chiến lược lai
Chọn mô hình tuần tự tốt nhất theo val NDCG@10. Pool ứng viên = Top-100 Covis ∪ Top-100 mô hình tuần tự tốt nhất.

| Kiến trúc | Kỹ thuật | Cài đặt |
|---|---|---|
| Song song | Weighted | β·norm(covis) + (1−β)·norm(seq), chọn β ∈ {0, 0.1, …, 1} trên val |
| Song song | Weighted 3 thành phần | covis + SASRec + BERT4Rec |
| Song song | Weighted động | β riêng theo nhóm độ dài lịch sử |
| Song song | Switching | dùng seq khi lịch sử ≥ L hoặc covis có < 20 ứng viên |
| Song song | Mixed | xen kẽ round-robin hai danh sách; RRF |
| Đường ống | Cascade | covis lọc Top-N, seq xếp hạng lại (strict, và bản có fallback) |
| Khối | Feature combination | SASRec+F |
| Đường ống | Meta-level / Stacking | LightGBM LambdaRank trên điểm và thứ hạng của các mô hình + meta-features (độ dài lịch sử, độ phổ biến, cùng tác giả/series/thể loại với phiên, …) |

### Đánh giá
- **Full ranking** trên toàn bộ item, loại item đã có trong lịch sử. Không dùng sampled metrics (Krichene & Rendle, KDD'20).
- **Đầu vào**: val dùng chuỗi train; test dùng train + item val. Mọi siêu tham số chọn trên **val**, báo cáo trên **test**.
- **Độ đo**: Precision@K, Recall@K, NDCG@K, MAP@K, MRR@K với K ∈ {5, 10, 20}. In thêm HR@K và Coverage@K.
- **Lưu ý khi đọc kết quả**: leave-one-out chỉ có **1 item đúng mỗi user**, nên:
  - Recall@K = HR@K;
  - Precision@K = HR@K / K (tối đa bằng 1/K);
  - MAP@K = MRR@K.

  Hàm `rank_metrics` cài đặt tổng quát cho nhiều ground truth, nên dùng được cho giao thức khác.
- **Mô hình lai** được xếp hạng trên pool ứng viên. Target nằm ngoài pool bị tính là trượt; notebook in ra "recall của pool".
- **Phân tích theo nhóm** (NDCG@10): theo độ dài lịch sử và theo độ phổ biến của target.

### Về dữ liệu "phiên" của Goodreads
Goodreads không có phiên click thật. Khoảng cách trung vị giữa hai sự kiện liên tiếp là ~127 giờ, và chỉ 14% target test cách sự kiện
trước đó ≤ 72 giờ. Vì vậy:
- "phiên" khi serve = **n item gần nhất** của user;
- bảng co-occurrence đếm cặp trong cùng phiên thời gian (gap được chọn trên val trong {24, 72, 168, 720} giờ).
