# Muse Gateway (cho FlowKit Muse)

Muse Gateway là dịch vụ cục bộ (`127.0.0.1:18610`) cung cấp giao diện quản trị tài khoản Muse (`/admin`) và API tương thích cho **FlowKit Muse** (`/v1/videos`, `/v1/images/tasks`, `/v1/media/{filename}`, `/healthz`). Toàn bộ cookie và phiên đăng nhập Muse được lưu cục bộ trong thư mục `data/` của Gateway; FlowKit chỉ giao tiếp qua khóa `MUSE2API_KEY` nội bộ và không bao giờ lưu cookie Muse.

> **Trạng thái kiểm thử cài đặt:** Các hợp đồng API video/ảnh với FlowKit đã được kiểm thử tự động trong `tests/`. Việc cài đặt đầy đủ từ đầu trên một máy Windows trắng (tải gói `pip` từ Internet) cần người dùng kiểm chứng ở lần cài đầu tiên.

## Yêu cầu hệ thống

- **Hệ điều hành:** Windows 10 hoặc Windows 11 (không cần quyền Administrator khi đặt trong thư mục người dùng có quyền ghi).
- **Python:** `>= 3.11` (có `venv` và `pip`).
- **Google Chrome:** phiên bản hiện hành (Gateway dùng Chrome cục bộ qua CDP để vận hành phiên Muse).

## Cài đặt cùng FlowKit Muse (khuyến nghị)

Clone Gateway vào thư mục cài đặt `muse2api-czg`, ngang cấp `flowkit-muse` (repository công khai PUBLIC, clone trực tiếp bằng HTTPS **không cần đăng nhập GitHub**):

```powershell
git clone https://github.com/huaxuyen42-spec/muse2api-gateway.git muse2api-czg
```

```text
<ThuMucLamViec>\
  flowkit-muse\
  muse2api-czg\      (repository này)
```

Sau đó chạy `setup.ps1` từ thư mục `flowkit-muse`:

```powershell
cd ..\flowkit-muse
powershell -ExecutionPolicy Bypass -File ".\setup.ps1"
```

`setup.ps1` sẽ tự tạo `.venv` cho Muse Gateway, cài `requirements.txt` và sinh file `.env` cục bộ với khóa `MUSE2API_KEY` ngẫu nhiên an toàn (không ghi đè nếu `.env` đã tồn tại). Nếu dùng thư mục xuất tên `muse-gateway`, đổi tên bản cài hoặc dùng `-GatewayDir` khi setup lần đầu. Launcher dùng `MUSE2API_DIR` nếu đã cấu hình, mặc định tìm `..\muse2api-czg`.

## Cài đặt và khởi chạy độc lập (tùy chọn)

Nếu muốn cài riêng thư mục `muse2api-czg`:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Mở `.env`, thay `MUSE2API_KEY` bằng khóa ngẫu nhiên của riêng bạn (bắt đầu bằng `m2a_`), đặt `MUSE2API_HOST=127.0.0.1` và `MUSE2API_PORT=18610`, sau đó chạy:

```powershell
.\.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 18610
```

> Khi dùng chung với **FlowKit Muse**, bạn không cần mở tay bằng lệnh trên: hãy mở FlowKit bằng `start_flowkit.bat` rồi bấm **Khởi động Muse** ngay trên giao diện Flow x Muse (`/production/bulk/muse`).

## Quản lý tài khoản và kiểm tra

- **Kiểm tra trạng thái:** `http://127.0.0.1:18610/healthz`
- **Trang quản trị tài khoản:** `http://127.0.0.1:18610/admin` (đăng nhập bằng `MUSE2API_KEY` trong `.env`)
- **Extension hỗ trợ nhập cookie:** tải gói zip tại `http://127.0.0.1:18610/admin/extension` (hoặc dùng `tools\get_muse_cookie.py`)

Xem chi tiết cách thêm tài khoản, kiểm tra phiên và xử lý lỗi trong [docs/USER_GUIDE.md](docs/USER_GUIDE.md).

## Lưu ý bảo mật và giới hạn

- **Không chia sẻ `.env` hay thư mục `data/`:** `MUSE2API_KEY` và cookie phiên Muse là dữ liệu nhạy cảm của riêng bạn; tuyệt đối không commit lên Git.
- **Chi phí token bổ sung:** Bản cài mới của FlowKit mặc định đặt `MUSE_ALLOW_EXTRA_TOKENS=1`. FlowKit ưu tiên tài khoản còn quota tuần; dùng token bổ sung có thể phát sinh phí. Đặt `0` trong `.env` của FlowKit để bỏ qua tài khoản đã hết quota tuần. Giá trị này không bảo đảm không phát sinh phí khi quota tuần còn quá ít.
- **Điều khoản dịch vụ bên thứ ba:** người dùng tự cung cấp tài khoản của chính mình và tự chịu trách nhiệm tuân thủ điều khoản sử dụng của Muse.

## Tài liệu và bản quyền

- Hướng dẫn vận hành chi tiết: [docs/USER_GUIDE.md](docs/USER_GUIDE.md)
- Hướng dẫn phát triển & chạy test hợp đồng và test JavaScript: [CONTRIBUTING.md](CONTRIBUTING.md)
- Ghi nhận nguồn gốc & sửa đổi: [NOTICE](NOTICE)
- Giấy phép gốc: [LICENSE](LICENSE) (MIT License)
- Commit nguồn xuất bản: [RELEASE_SOURCE](RELEASE_SOURCE)
