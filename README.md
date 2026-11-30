# Mini QA Forum

Diễn đàn hỏi đáp cho trường học, viết bằng Flask và MongoDB Atlas. Học sinh và giáo viên đăng nhập, xem lớp môn học hoặc chủ đề chung, đăng câu hỏi và phản hồi. Giáo viên có thể duyệt hoặc hủy duyệt câu trả lời đúng. `seed.py` tạo dữ liệu mẫu cho 1 quản trị viên, 70 giáo viên, 1.500 học sinh, 210 lớp môn học, 5 chủ đề chung, 1.000 bài viết, 4.000 phản hồi.

## Chạy ứng dụng

Dùng Python 3.10 trở lên. `requirements.txt` ghim ba phụ thuộc trực tiếp là Flask, PyMongo và bcrypt. Pip tự cài các phụ thuộc gián tiếp.

```bash
python3 -m venv venv
source venv/bin/activate
python -m pip install -r requirements.txt
```

Đặt `MONGODB_URI` hoặc `MONGO_URI` trong biến môi trường hoặc file `.env` ở thư mục gốc. Ứng dụng chọn database `school_forum`. 

Chạy ứng dụng tại cổng 5000:

```bash
python3 api/index.py
```

Để nạp lại dữ liệu mẫu và tạo index:

```bash
python3 seed.py
python3 ensure_indexes.py
```

**Lưu ý:** `seed.py` xóa các collection cũ trước khi nạp dữ liệu.

`ensure_indexes.py` quản lý 9 index phụ trên 5 collection. Có thể chạy riêng để bổ sung index còn thiếu cho dữ liệu đã có. Script giữ nguyên index đúng cấu hình và báo lỗi nếu một index cùng tên có cấu hình khác.



## Unit test

```bash
MONGODB_URI=mongodb://unit-test.invalid:27017 python3 -m unittest discover -s tests -v
```

Test dùng URI giả và mock các thao tác dữ liệu cần thiết. Test không đọc hoặc kết nối database trong `.env`.

## Thực nghiệm index

`benchmark/benchmark.py` reset `school_forum` một lần, nạp lũy tiến 5.000 → 50.000 → 100.000 document (giữ `_id` và cho `createdAt` tăng liên tục), đo trước/sau 9 index tại mỗi mốc, rồi reset về seed mặc định. Chỉ chạy khi dữ liệu trong database đều là giả lập.

```bash
venv/bin/python -u benchmark/benchmark.py
```


## Benchmark replica set, transaction và tải

```bash
venv/bin/python -u benchmark/benchmark.py --mode suite --location "Hà Nội"
```

Các chế độ độc lập dùng một bộ dữ liệu benchmark đã có index. Chúng xác minh replica set và transaction, sau đó chỉ chạy phép đo được chọn và dọn các bài thử của mình.

```bash
venv/bin/python -u benchmark/benchmark.py --mode verify --scales 5000 --location "Hà Nội"
venv/bin/python -u benchmark/benchmark.py --mode concurrency --scales 5000 --location "Hà Nội"
venv/bin/python -u benchmark/benchmark.py --mode writes --scales 5000 --location "Hà Nội"
```
