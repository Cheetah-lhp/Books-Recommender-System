# Hệ thống gợi ý sách

[Đặt bundle item–item full và chạy web bằng Docker](model/deployment_assets/README.md).

[Train mới trên Kaggle: hai lượt train/validation và test/export](model/RETRAIN_V2.md).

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
tham số. Nếu Input chỉ có Git LFS pointer, để `DATA_ROOT = ""` và đặt
`FETCH_FULL_LFS = True` để tải riêng sáu bảng cần thiết lên Kaggle (~1,94 GiB;
tính vào hạn mức GitHub LFS của repo).

Ở chế độ full, notebook có bốn cell train theo thứ tự Popularity → ALS → Content
→ Hybrid. Chọn **Save Version → Save & Run All** để Kaggle chạy toàn bộ các cell
trong một phiên độc lập; khi phiên bản chạy thành công, model artifacts và báo
cáo trong `/kaggle/working/books-results/` sẽ có ở Output để gắn làm Input cho
notebook khác. Full bỏ item-item vì bước ghép cặp sách dễ vượt RAM và disk Kaggle.
Mỗi mô hình chạy trong một tiến trình Spark riêng; notebook kiểm tra disk định
kỳ và dọn thư mục Spark temp sau khi tiến trình dừng. Nếu chạy tương tác từng
cell, sau mỗi mô hình chọn **Save Version → Quick Save** và bật **save output
files** để lưu checkpoint. Manifest ghi `completed_models`; chạy lại cell sẽ bỏ
qua mô hình đã xong. Để tiếp tục ở phiên Kaggle mới, gắn output đã lưu làm Input,
đặt `RESUME_RUN_ID` và `RESUME_ARTIFACTS_FROM` tới thư mục run artifact; sau đó
cần chạy lại `prepare` vì dữ liệu tạm không được giữ qua phiên. Một phiên bản
Save & Run All bị lỗi không bảo đảm giữ được checkpoint trung gian.
ALS full dùng 64 user blocks và 64 item blocks thay vì mặc định 10 của Spark để
giảm kích thước mỗi block khi tạo mô hình; đây là biện pháp giảm nguy cơ tràn
Java heap, không bảo đảm Kaggle đủ tài nguyên để train toàn bộ 206 triệu tương tác.
Kaggle chỉ lưu tối đa 20 GiB output; notebook dừng trước mốc 18 GiB output hoặc
khi disk còn dưới 5 GiB. Đây là ngưỡng phòng ngừa, không bảo đảm train full sẽ
vừa RAM, disk và thời gian phiên Kaggle.

Notebook mặc định đánh giá thử 20 người dùng; đặt
`EVAL_MAX_USERS = None` khi muốn đánh giá toàn tập và đã chuẩn bị đủ thời gian,
tài nguyên. Báo cáo được lưu dưới `/kaggle/working/books-results/reports/`.

## Tuning Hybrid trên validation

Mở [notebook tuning Kaggle](notebooks/kaggle_hybrid_tuning.ipynb), gắn Output của
lượt full đã train vào Input rồi chọn **Save & Run All**. Notebook mặc định dùng
run `kaggle-full-20261204T002229Z` và 500 người dùng validation; có thể đổi
`RESUME_RUN_ID` và `VALIDATION_USERS` trong cell tham số. Trước khi chạy trên
Kaggle, nhánh `demo-ete` được notebook clone phải chứa các lệnh CLI tuning mới.
Nếu artifacts chỉ nằm ở một version notebook cũ, mở đúng version đó trong
Notebook Viewer, chọn **Output → New Dataset/Create Dataset**, đặt Dataset ở chế
độ riêng tư rồi gắn Dataset vào Input của notebook tuning. Add Input trực tiếp
từ notebook có thể chỉ lấy Output của version mới nhất.

Notebook chạy lại `prepare` vì dữ liệu processed trong `/kaggle/temp` không được
lưu qua phiên. Nó khôi phục model artifacts, lần lượt lưu ứng viên Popularity,
ALS và Content thành Parquet trong `/kaggle/working/books-results/tuning/`, rồi
thử năm bộ trọng số Hybrid trên **validation**. Không có bước train hoặc đánh
giá test. Mỗi nguồn ứng viên là một cell riêng; khi chạy tương tác có thể Quick
Save với **save output files** sau từng nguồn. Ở phiên mới, gắn Output đã lưu
vào Input; notebook tự khôi phục các bảng ứng viên đã hoàn tất và bỏ qua chúng.
Chỉ gắn một Output chứa run này để notebook tìm đúng thư mục artifacts.

`validation_report.json` chứa candidate recall, baseline Popularity và chỉ số
cho từng bộ trọng số. `selected_hybrid.json` chứa bộ được chọn theo NDCG@10,
sau đó Recall@10/20. Notebook không sửa config của run đã train hoặc tự áp dụng
trọng số vào web.

## Kiểm tra Hybrid đã chọn trên test

Mở [notebook Kaggle đánh giá test](notebooks/kaggle_hybrid_test.ipynb), gắn
**Dataset artifacts** và **Dataset chứa `selected_hybrid.json`** làm hai Input
riêng, rồi chọn **Save & Run All**. Notebook tự tìm thư mục run theo
`manifest.json`, kể cả khi Dataset chỉ chứa `artifacts/<run_id>/` hoặc trực
tiếp `<run_id>/`; nó cũng tìm `selected_hybrid.json` ở bất kỳ cấp thư mục nào
trong Input. Có thể dùng một Notebook Output nếu chứa đủ cả hai. Nếu Output chỉ
còn ở một version cũ, tạo Dataset riêng tư từ Output của đúng version đó như
hướng dẫn phía trên. Khi có nhiều bản khác nhau của cùng run, đặt
`ARTIFACTS_INPUT` hoặc `SELECTED_FILE` tường minh trong cell đầu. Notebook mặc
định dùng 200 người dùng test của run
`kaggle-full-20261204T002229Z`; đổi `TEST_USERS` nếu muốn đánh giá quy mô khác.

Notebook chạy lại `prepare` từ dữ liệu nguồn, khôi phục model artifacts, cache
ứng viên test theo từng nguồn và đánh giá **trọng số cố định từ validation**.
Nó không train hay chọn lại trọng số trên test. Kết quả nằm trong
`/kaggle/working/books-results/test_evaluation/<run_id>/test-200/test_report.json`:
Popularity, Hybrid mặc định và Hybrid đã chọn được so sánh trên cùng tập test.
Các cache có thể khôi phục từ một Output đã lưu nếu phiên Kaggle bị ngắt.
Không cần tải toàn bộ model về máy; chỉ cần gửi `test_report.json` để phân tích.

## Thử nghiệm RRF trên validation và test mới

Mở [notebook Kaggle RRF](notebooks/kaggle_rrf_experiment.ipynb), gắn Dataset
model artifacts và Dataset `selected_hybrid.json` như lượt test trước. Có thể
gắn thêm Output tuning nếu còn cache ứng viên validation; notebook tự dùng lại
cache hợp lệ hoặc tạo lại các nguồn còn thiếu. Giữ `FETCH_FULL_LFS = True` nếu
muốn tải Parquet trong Kaggle, rồi chọn **Save & Run All**. Notebook không train
lại mô hình ALS/Content.

RRF cộng thứ hạng ALS, Content và Popularity thay vì chuẩn hóa rồi cộng điểm.
Notebook thử bảy cấu hình trên 500 user validation và cố định cấu hình tốt nhất
theo NDCG@10. Sau đó, nó bỏ qua 200 user test đã xem, cache 200 user test tiếp
theo và so sánh Popularity, Hybrid min-max cũ, RRF trên cùng nhóm mới. Hai file
cần gửi là `validation-500/rrf_validation_report.json` và
`fresh-test-200-after-200/rrf_fresh_test_report.json` trong
`/kaggle/working/books-results/rrf_experiment/<run_id>/`. Cache từng nguồn có
thể khôi phục từ Output đã lưu sau khi phiên Kaggle ngắt.

[Kết quả RRF offline](model/RRF_RESULTS.md) ghi lại số liệu validation/test.
[Notebook và hướng dẫn tích hợp Session](model/SESSION_INTEGRATION.md) đánh giá
RRF và Session trên cùng user, rồi xuất điều kiện bật. Web demo hiện dùng RRF
để xếp hạng ứng viên ALS/Content/Popularity khi có lịch sử, còn cold start giữ
weighted. Đặt `ML_RANKER=weighted` trong `.env` để trở lại cách xếp hạng cũ;
`GET /health` của model cho biết ranker đang chọn. Bundle demo `remote-demo`
khác run full Kaggle nên không dùng số liệu offline full để tuyên bố hiệu quả
của web. Session trên `main` có endpoint và hàng gợi ý riêng, chưa trộn vào
đường RRF vì gate tích hợp chưa đạt.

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
