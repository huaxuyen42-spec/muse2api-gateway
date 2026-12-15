# Hướng dẫn sử dụng Muse Gateway

Tài liệu này hướng dẫn cấu hình, thêm tài khoản Muse và vận hành **Muse Gateway** cục bộ trên Windows 10/11 cùng với **FlowKit Muse**.

---

## 1. Cấu hình `.env` cục bộ

Nếu bạn đã chạy `setup.ps1` từ `flowkit-muse`, file `.env` trong thư mục `muse2api-czg` đã được tạo sẵn với một khóa `MUSE2API_KEY` ngẫu nhiên an toàn.

Các biến quan trọng trong `.env` của Muse Gateway:

| Biến | Giá trị khuyến nghị | Ý nghĩa |
|---|---|---|
| `MUSE2API_KEY` | `m2a_<chuỗi ngẫu nhiên>` | Khóa xác thực API và trang quản trị `/admin` (không giữ giá trị mẫu) |
| `MUSE2API_HOST` | `127.0.0.1` | Chỉ lắng nghe trên loopback nội bộ |
| `MUSE2API_PORT` | `18610` | Cổng HTTP mặc định ghép cặp với FlowKit cổng `8100` |
| `MUSE2API_CHROMIUM` | Đường dẫn `chrome.exe` (tùy chọn) | Trình duyệt Chrome dùng cho phiên Muse |
| `MUSE2API_CDP_PORT` | `19210` | Cổng Chrome DevTools Protocol nội bộ |
| `MUSE2API_CONCURRENCY` | `2` | Số luồng xử lý song song tối đa trên Gateway |

> Không chia sẻ file `.env`, không dán `MUSE2API_KEY` vào mã nguồn hay log công khai.

---

## 2. Khởi động và dừng Muse Gateway

### Cách 1: Qua giao diện FlowKit Muse (khuyến nghị)
1. Chạy `start_flowkit.bat` trong thư mục `flowkit-muse`.
2. Mở `http://127.0.0.1:5173/production/bulk/muse`.
3. Ở mục **Muse Gateway**, bấm **Khởi động Muse** (và bấm **Tắt Muse** khi không còn tác vụ nào đang chạy).

FlowKit luôn kiểm tra cổng `18610`, từ chối khởi động trùng nếu đã chạy hoặc bị tiến trình lạ giữ cổng, và từ chối tắt khi còn tác vụ đang chạy.

### Cách 2: Khởi động trực tiếp từ PowerShell
```powershell
.\.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 18610
```

Kiểm tra Gateway đã sẵn sàng:
```powershell
curl.exe -s http://127.0.0.1:18610/healthz
```

---

## 3. Thêm tài khoản Muse của chính bạn

1. Mở `http://127.0.0.1:18610/admin` trong trình duyệt.
2. Nhập giá trị `MUSE2API_KEY` từ file `.env` cục bộ.
3. Lấy cookie đăng nhập từ tài khoản Muse của chính bạn bằng một trong hai cách:
   - **Dùng Chrome Extension của Gateway:** tải file zip tại `http://127.0.0.1:18610/admin/extension`, giải nén, mở `chrome://extensions` -> bật Developer mode -> **Load unpacked** -> đăng nhập `muse.ai` và nhập cookie vào Gateway.
   - **Dùng script hỗ trợ:** chạy `.\.venv\Scripts\python.exe tools\get_muse_cookie.py` và làm theo hướng dẫn trên màn hình.
4. Trên trang `/admin`, dùng nút kiểm tra tài khoản (gọi `POST /admin/accounts/{id}/test`) để xác nhận phiên hợp lệ và đọc quota tuần.

> **Ngôn ngữ giao diện `muse.ai`:** Không bắt buộc chuyển tài khoản Muse sang tiếng Anh. Muse Gateway hỗ trợ trực tiếp giao diện **tiếng Việt**, **tiếng Anh** và **tiếng Trung** cho đọc quota, đính kèm ảnh tham chiếu, gửi prompt và tải ảnh/video kết quả.

---

## 4. Xử lý lỗi thường gặp

| Lỗi | Cách xử lý |
|---|---|
| FlowKit báo `Gateway chưa có MUSE2API_KEY` | Kiểm tra `.env` trong thư mục Muse Gateway có dòng `MUSE2API_KEY=m2a_...` hợp lệ (không để trống hoặc giữ giá trị mẫu). |
| Báo xung đột cổng `18610` | Kiểm tra xem đã có bản Gateway khác đang chạy chưa; đóng tiến trình chiếm cổng `18610` trước khi khởi động lại. |
| Tài khoản báo hết phiên / lỗi đăng nhập | Mở `/admin`, cập nhật lại cookie mới cho tài khoản đó rồi kiểm tra lại phiên. |
| Không mở được Chrome khi tạo tác vụ | Kiểm tra Google Chrome đã cài đặt và đường dẫn `MUSE2API_CHROMIUM` trong `.env` khớp với `chrome.exe` trên máy. |

---

## 5. Cập nhật và bảo toàn dữ liệu

Trước khi cập nhật mã nguồn Gateway, hãy dừng Gateway (khi không còn tác vụ đang chạy) và sao lưu:
- `.env` (chứa khóa `MUSE2API_KEY` và cấu hình cổng/Chrome).
- Thư mục `data/` (chứa danh sách tài khoản, cookie và media tạm).

Sau đó kéo mã nguồn mới và cập nhật gói:

```powershell
git pull --ff-only
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Các file `.env` và `data/` nằm ngoài Git nên không bị ghi đè khi chạy `git pull --ff-only`.

---

## 6. Giới hạn và lưu ý trách nhiệm

- **Chi phí token bổ sung:** Bản cài mới của FlowKit đặt `MUSE_ALLOW_EXTRA_TOKENS=1`. FlowKit ưu tiên tài khoản còn quota tuần; token bổ sung có thể phát sinh phí. Đặt `0` trong `.env` của FlowKit để bỏ qua tài khoản đã hết quota tuần. Muse vẫn có thể dùng token bổ sung nếu quota tuần còn quá ít.
- **Điều khoản dịch vụ bên thứ ba:** bạn tự quản lý tài khoản của mình và tự chịu trách nhiệm tuân thủ điều khoản sử dụng của Muse.
