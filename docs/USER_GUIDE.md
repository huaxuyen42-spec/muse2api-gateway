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

### 3.1. Cơ chế tự gia hạn phiên One-Tap (30/90 ngày) và giới hạn thực tế

- **Điều kiện kích hoạt:** Khi nhập cookie từ trình duyệt đã lưu đăng nhập `muse.ai` (qua Extension của Gateway hoặc `tools\get_muse_cookie.py`) có kèm cookie `__Host-hatch_one_tap` còn hạn (hiển thị nhãn `免密✓` / `OT✓` tại cột thời hạn trên `/admin`).
- **Cách hoạt động:** Ngoài chu kỳ gia hạn thuê bao VM 48 giờ (`hatch_vml`), tiến trình bảo trì nền 15 phút của Gateway sẽ chủ động gọi giao thức One-Tap gốc khi `hatch_sess` / thiết bị còn dưới 15 ngày hoặc `__Host-hatch_one_tap` còn dưới 30 ngày (đồng thời thử phục hồi đúng 1 lần khi `/api/session` trả `HTTP 401`) để nhận lại `hatch_sess` mới (~30 ngày) và `__Host-hatch_one_tap` mới (~90 ngày) qua đúng proxy riêng của từng tài khoản. Nếu gia hạn thất bại, cookie hợp lệ hiện có vẫn được giữ nguyên và hệ thống không lặp lại liên tục.
- **Không có hiệu lực vĩnh viễn — khi nào vẫn cần đăng nhập thủ công:** Cookie **không** tồn tại vĩnh viễn. Bạn vẫn phải mở `muse.ai` đăng nhập lại và nhập lại cookie mới vào `/admin` trong các trường hợp sau:
  1. Cookie nhập ban đầu không chứa `__Host-hatch_one_tap`.
  2. Máy tắt hoặc không chạy Gateway quá thời hạn sống thực tế của `__Host-hatch_one_tap` (~90 ngày).
  3. Bạn chủ động bấm **Đăng xuất** hoặc đổi mật khẩu/thông tin bảo mật trên `muse.ai`.
  4. Phía `muse.ai` thu hồi phiên từ máy chủ, yêu cầu xác thực hai yếu tố (**2FA**), hoặc yêu cầu xác nhận kích hoạt lại tài khoản.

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

Muse Gateway chạy ở chế độ **FlowKit managed deployment** (`MUSE2API_MANAGED_DEPLOYMENT=1` mặc định): trang `/admin` chỉ kiểm tra phiên bản từ kho `huaxuyen42-spec/muse2api-gateway` và **khóa cứng** các thao tác tự nâng cấp/ghi đè trực tuyến (`HTTP 409`) để tránh làm mất các bản vá tương thích với FlowKit.

Để cập nhật Gateway đúng cách:

1. Đảm bảo không còn tác vụ tạo ảnh/video nào đang chạy rồi bấm **Tắt Muse** trên giao diện FlowKit (hoặc dừng tiến trình Gateway).
2. Sao lưu dự phòng `.env` (chứa `MUSE2API_KEY`) và thư mục `data/` (chứa tài khoản, cookie và media tạm).
3. Mở PowerShell tại thư mục Muse Gateway (`muse2api-czg`) và kéo mã nguồn mới bằng `git pull --ff-only`:

```powershell
git pull --ff-only
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

4. Bấm **Khởi động Muse** lại từ giao diện FlowKit. Các file `.env` và `data/` nằm ngoài Git nên không bị ghi đè khi chạy `git pull --ff-only`.

---

## 6. Giới hạn và lưu ý trách nhiệm

- **Chi phí token bổ sung:** Bản cài mới của FlowKit đặt `MUSE_ALLOW_EXTRA_TOKENS=1`. FlowKit ưu tiên tài khoản còn quota tuần; token bổ sung có thể phát sinh phí. Đặt `0` trong `.env` của FlowKit để bỏ qua tài khoản đã hết quota tuần. Muse vẫn có thể dùng token bổ sung nếu quota tuần còn quá ít.
- **Điều khoản dịch vụ bên thứ ba:** bạn tự quản lý tài khoản của mình và tự chịu trách nhiệm tuân thủ điều khoản sử dụng của Muse.
