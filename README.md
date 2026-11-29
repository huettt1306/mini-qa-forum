# Mini QA Forum

Diễn đàn hỏi đáp cho trường học, viết bằng Flask và MongoDB Atlas. Học sinh và giáo viên đăng nhập, xem lớp môn học hoặc chủ đề chung, đăng câu hỏi và phản hồi. Giáo viên có thể duyệt hoặc hủy duyệt câu trả lời đúng. `seed.py` tạo dữ liệu mẫu cho 1 quản trị viên, 70 giáo viên, 1.500 học sinh, 210 lớp môn học, 5 chủ đề chung, 1.000 bài viết, 4.000 phản hồi.

## Chạy ứng dụng

Cài thư viện trong `requirements.txt`, đặt `MONGO_URI` trong `.env` ở thư mục gốc (hoặc biến môi trường), đặt `SECRET_KEY` khi deploy, rồi chạy:

```bash
python3 api/index.py
```

Để nạp lại dữ liệu mẫu:

```bash
python3 seed.py
```

**Lưu ý:** `seed.py` xóa các collection cũ trước khi nạp dữ liệu.

Index được quản lý riêng. Sau khi seed, chạy `python3 ensure_indexes.py` để tạo các index còn thiếu. Script này không xóa dữ liệu. Có thể đo truy vấn trước và sau khi chạy để so sánh hiệu năng.

Ứng dụng hỗ trợ tìm và lọc bài theo không gian, dashboard admin, báo cáo giáo viên và đổi mật khẩu. Bài viết và phản hồi chỉ nhận văn bản; không lưu ảnh.

## Unit test

```bash
python3 -m unittest discover -s tests -v
```

Test dùng URI giả và mock các thao tác dữ liệu cần thiết. Test không đọc hoặc kết nối database trong `.env`.

## Thực nghiệm index

`benchmark/benchmark.py` reset `school_forum` một lần, nạp lũy tiến 5.000 → 50.000 → 100.000 document (giữ `_id` và cho `createdAt` tăng liên tục), đo trước/sau 9 index tại mỗi mốc, rồi reset về seed mặc định. Chỉ chạy khi dữ liệu trong database đều là giả lập.

```bash
venv/bin/python -u benchmark/benchmark.py
```

Mặc định mỗi truy vấn chạy 2 lượt làm nóng, 12 lượt `explain` và 12 lượt thật. Có thể chọn mốc và truy vấn: `--scales 100000 --queries regex_hot --server-repeats 10 --client-repeats 10`. Chọn riêng mốc 100.000 vẫn nạp lũy tiến qua 5.000 và 50.000 nhưng không đo ở hai mốc đó. Lượt chạy một phần được lưu riêng dưới `benchmark_results/runs/`. `--keep-data` giữ bộ benchmark sau khi chạy; khi đó `--reuse-existing --phase after --scales 100000 --queries regex_hot` chỉ đo trên dữ liệu có đủ index. Chế độ mặc định luôn khôi phục seed phát triển.

Bảng và biểu đồ dùng trung vị thời gian server từ nhiều lượt `explain` và trung vị thời gian ứng dụng từ các lượt truy vấn thật đo bằng `perf_counter`. `benchmark_chart.svg` đặt hai số đo cạnh nhau cho từng truy vấn, với chú giải trước và sau khi tạo index. Kết quả gồm `results.json`, `benchmark_summary.md`, `benchmark_table.csv` và `benchmark_chart.svg` trong `benchmark_results/`. Có thể tạo riêng một bộ dữ liệu bằng `venv/bin/python seed.py --scale 50000` rồi chạy `venv/bin/python ensure_indexes.py` nếu cần index.

## Benchmark replica set, transaction và tải

`suite` sử dụng cùng `school_forum` và cùng vòng đời reset/seed như benchmark index. Mỗi mốc giữ phép đo đọc trước/sau index, rồi đo đọc đồng thời và đo ghi. Bộ kiểm chứng yêu cầu quan sát được 1 PRIMARY, 2 SECONDARY đang hoạt động, cùng với kết quả commit và rollback đúng. Nếu chưa đủ bằng chứng hoặc một kiểm chứng thất bại, chương trình lưu kết quả kiểm chứng và dừng trước khi đo tải.

```bash
venv/bin/python -u benchmark/benchmark.py --mode suite --location "Hà Nội"
```

Thêm `--scales 5000` để chỉ đo mốc nhỏ nhất hoặc `--keep-data` để giữ bộ benchmark cuối cùng. Dùng `--cluster` để ghi tier và vùng của cluster nếu biết. Có thể đặt `BENCHMARK_LOCATION` thay cho `--location`. Mặc định mỗi workload chạy 3 lượt ở 1, 10 và 20 luồng với 60 thao tác mỗi loại và timeout 10 giây cho mỗi thao tác. Có thể thay đổi bằng `--load-repeats`, `--operations` và `--timeout-seconds`.

Các chế độ độc lập dùng một bộ dữ liệu benchmark đã có index. Chúng xác minh replica set và transaction, sau đó chỉ chạy phép đo được chọn và dọn các bài thử của mình.

```bash
venv/bin/python -u benchmark/benchmark.py --mode verify --scales 5000 --location "Hà Nội"
venv/bin/python -u benchmark/benchmark.py --mode concurrency --scales 5000 --location "Hà Nội"
venv/bin/python -u benchmark/benchmark.py --mode writes --scales 5000 --location "Hà Nội"
```

Các lượt mới lưu trong `benchmark_results/runs/`. `benchmark_load.md` có bảng kiểm chứng, số liệu và so sánh khả năng mở rộng. `benchmark_load.csv` chứa các chỉ số theo mốc, số luồng và thao tác. `results.json` lưu mẫu từng lượt, lỗi và kiểm tra số comment trên từng bài. Chế độ `suite` cũng xuất các báo cáo index cũ trong thư mục của lượt chạy.

Khi có số liệu tải, `benchmark_throughput.svg` và `benchmark_p95.svg` vẽ thông lượng và p95 theo số luồng. Mỗi đường trong một ô tương ứng với một quy mô dữ liệu. Phần đo ghi của biểu đồ p95 còn đặt bài riêng và bài chung trên cùng thang đo ở từng mốc. Đường dọc đánh dấu số luồng bằng `maxPoolSize` để đối chiếu với điểm thay đổi của thông lượng và p95.

`benchmark_summary.md` và `benchmark_table.csv` cũng tổng hợp hai phép đo thêm phản hồi bằng transaction khi JSON có dữ liệu ghi.
