# Hướng dẫn phát triển & đóng góp — Muse Gateway

Tài liệu này dành cho lập trình viên phát triển, kiểm thử và đóng góp mã nguồn cho **Muse Gateway** (`muse2api-czg`).

## 1. Kiến trúc và các thành phần chính

- `app.py`: máy chủ FastAPI cung cấp các nhóm API:
  - Sức khỏe: `GET /healthz`
  - Quản trị tài khoản & media: `/admin`, `/admin/status`, `/admin/accounts`, `/admin/tasks`, `/admin/media`, `/admin/extension`
  - Tạo video & media cho FlowKit: `POST /v1/videos`, `GET /v1/videos/{task_id}`, `GET /v1/media/{filename}`
  - Tạo ảnh ghim theo tác vụ bền vững: `POST /v1/images/tasks`, `GET /v1/images/tasks/{id}`, `GET /v1/images/tasks/by-key`
- `flowkit_image.py`: hợp đồng tác vụ tạo ảnh ghim một lần gửi cho FlowKit.
- `engine.py`, `cdp.py`, `proxy.py`: tự động hóa phiên trình duyệt qua CDP và proxy theo từng tài khoản.
- `store.py`, `config.py`, `thumbnails.py`, `generation_timing.py`, `composer_diagnostics.py`: lưu trữ cục bộ, cấu hình và chẩn đoán.
- `admin.html`, `extension/`, `tools/`: giao diện quản trị và công cụ nhập cookie cục bộ.
- `tests/`: test hợp đồng FlowKit, test JavaScript và các script kiểm tra của upstream. Không phải mọi file đều chạy qua `pytest`.

## 2. Phân biệt repository phát triển và repository phát hành

- **Repository phát triển (branch `flowkit-patch`):** nơi phát triển và kiểm thử bản vá tương thích FlowKit trên nền upstream `czg86389-hub/muse2api`.
- **Repository phát hành (bản này):** được xuất sạch theo allowlist từ commit SHA ghi trong `RELEASE_SOURCE`, không mang lịch sử nội bộ, dữ liệu runtime hay tài khoản thật.

## 3. Chạy môi trường phát triển và bộ test

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install pytest httpx
```

Chạy các test hợp đồng video và ảnh với dữ liệu tạm, không dùng tài khoản thật:

```powershell
$run = Join-Path $env:TEMP ("gw-test-" + [guid]::NewGuid().ToString("N").Substring(0,8))
New-Item -ItemType Directory -Force "$run\tmp","$run\basetemp" | Out-Null
$env:TEMP = "$run\tmp"; $env:TMP = "$run\tmp"
.\.venv\Scripts\python.exe -m pytest tests/test_flowkit_video_contract.py tests/test_flowkit_image_tasks.py -q --basetemp="$run\basetemp"
```

Hai test JavaScript mô phỏng trang quản trị và extension chỉ cần Node.js. Chạy từ thư mục Gateway:

```powershell
node tests/test_admin_api_error_messages.mjs
node tests/test_extension_cookie_store.mjs
```

Không chạy `pytest tests/` làm tiêu chí nghiệm thu. Một số script upstream đọc tham số CLI hoặc thực thi kiểm tra ngay khi import. Không chạy script live hoặc test tiêu quota trong quy trình này.

## 4. Quy trình branch, Pull Request và bảo mật

1. Tạo nhánh riêng cho mỗi thay đổi nhỏ:
   ```powershell
   git checkout -b fix/mo-ta-ngan
   ```
2. Giữ tương thích với hợp đồng FlowKit (`test_flowkit_video_contract.py` và `test_flowkit_image_tasks.py`): không tự xoay tài khoản khi FlowKit đã ghim `account_id`, giữ nguyên kiểm tra `Idempotency-Key`.
3. Kiểm tra `git diff --check` và chạy test trước khi gửi PR.
4. **Tuyệt đối không commit:** `.env`, khóa `MUSE2API_KEY` thật, `data/accounts.json`, cookie phiên Muse, media người dùng, log hoặc đường dẫn máy cá nhân.
