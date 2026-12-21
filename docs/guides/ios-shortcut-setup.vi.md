# Hướng dẫn cài đặt & sử dụng iOS Shortcut cho ParseHubBot

*(Xem bản tiếng Anh: [ios-shortcut-setup.md](ios-shortcut-setup.md))*

Tài liệu này hướng dẫn từng bước cách mở cổng **Shortcut HTTP API** (`127.0.0.1:8788`), tạo token truy cập, kiểm tra endpoint, và dựng **iOS Shortcut** trên iPhone để lưu ảnh/video trực tiếp vào **Ảnh (Photos)** hoặc **Tệp (Files)** mà không cần gửi qua Telegram.

## Tổng quan luồng hoạt động

```mermaid
flowchart LR
    A["iPhone Shortcut (Share Sheet / Widget)"] -->|"HTTPS (Bearer Token)"| B["Tailscale Funnel / Cloudflared"]
    B -->|"127.0.0.1:8788"| C["ParseHubBot Shortcut API"]
    C -->|"Chuẩn hóa ảnh & video cho iOS"| D["Spool tạm (.shortcut_spool)"]
    C -->|"<= 250 MB"| E["Lưu thẳng vào iOS Photos"]
    C -->|"> 250 MB (?dl= ticket)"| F["Mở Safari / Lưu vào Tệp (Files)"]
```

**Giới hạn & thông số mặc định trên server:**
- **Rate limit:** `10` lần gửi job/phút theo từng token và `20` lần/phút theo IP; quá ngưỡng trả `429` kèm `Retry-After`.
- **Giới hạn file & số lượng:** Tối đa `30` ảnh/video mỗi bài, tối đa `500 MB`/file, tổng spool tạm tối đa `2 GB`.
- **Phân luồng lưu trên iOS:** File `<= 250 MB` (`save_target: "photos"`) tải bằng Bearer token và lưu thẳng vào **Ảnh (Photos)**; file `> 250 MB` (`save_target: "files"`) mở qua `?dl=<ticket>` trên Safari/Files để tránh tràn RAM ứng dụng Phím tắt.
- **Thời hạn & chuẩn hóa:** Kết quả + link tải có hiệu lực **10 phút**; bot tự giữ nguyên `JPEG/PNG/GIF` độ phân giải gốc, chuyển `HEIC/AVIF/WebP tĩnh` sang `JPEG` nền trắng, chuyển `WebP động` và video `VP9/không tương thích` sang `H.264/AAC MP4 (+faststart)` (giữ nguyên `H.264`/`HEVC` tương thích).

---

## Bước 1: Chạy Bot & mở HTTPS công khai

### 1.1 Khởi động ParseHubBot
- **Chạy Docker (khuyên dùng):** `docker compose up -d --build` (Compose đã bật `--shortcut-bind-all` bên trong container và chỉ publish port ra `127.0.0.1:8788:8788` trên máy host).
- **Chạy trực tiếp (`uv`):** `uv run bot.py` (mặc định chỉ lắng nghe `127.0.0.1:8788`).

### 1.2 Mở HTTPS bằng Tailscale Funnel (khuyên dùng)
Tailscale Funnel cấp sẵn chứng chỉ HTTPS dạng `https://<node>.<tailnet>.ts.net` và trỏ thẳng vào `127.0.0.1:8788`; bạn bè được chia sẻ Shortcut **không cần** cài hay tham gia Tailscale.

```bash
tailscale funnel --bg 8788
tailscale funnel status
```

> **Lưu ý:** Khi dùng **Tailscale Funnel**, luôn giữ `SHORTCUT_TRUST_CF_HEADER=false` (mặc định) trong `.env` để tránh client giả mạo header `CF-Connecting-IP`.

### 1.3 Hoặc dùng Cloudflared Tunnel (tùy chọn)
1. Trỏ Public Hostname của Cloudflared về `http://127.0.0.1:8788`.
2. Thêm `SHORTCUT_TRUST_CF_HEADER=true` vào `.env` rồi khởi động lại bot để rate limiter đọc `CF-Connecting-IP`.

> **Lưu ý:** Cloudflare Tunnel giới hạn timeout 100 giây mỗi request HTTP; nhờ cơ chế `POST /api/v1/jobs?wait=15` + polling `202`, mọi request đều hoàn tất dưới ngưỡng này.

---

## Bước 2: Tạo & quản lý Token trên Telegram (`/admin`)

1. Mở chat riêng với bot bằng tài khoản **Admin** và gửi lệnh `/admin`.
2. Chọn **`🔑 Shortcut Tokens`** (hoặc tiếng Việt tương ứng) → **`Create Token / Tạo token`**.
3. Nhập tên gợi nhớ (ví dụ `iPhone-CaNhan`, `BanBe-Minh`, tối đa 64 ký tự, không chứa `|` hay xuống dòng).
4. Bot gửi bí mật token **một lần duy nhất** trong tin nhắn riêng — copy lưu lại ngay.
5. Khi cần khóa quyền, vào lại `/admin` → chọn token → **`Delete Selected / Xóa đã chọn`**: token bị thu hồi ngay lập tức (`401` cho cả polling và link `?dl=`).

*(Tùy chọn: có thể khai báo thêm token tĩnh chỉ đọc trong `.env` qua `SHORTCUT_API_TOKENS='{"iphone":"mat-khau-toi-thieu-16-ky-tu"}'`).*

---

## Bước 3: Kiểm tra endpoint bằng `scripts/shortcut_smoke.py`

Trước khi dựng phím tắt trên iPhone, chạy smoke test để chắc chắn local `8788` và HTTPS công khai hoạt động đúng:

**PowerShell (Windows):**
```powershell
$env:SHORTCUT_SMOKE_TOKEN = "<token-cua-ban>"
# Kiểm tra local loopback
uv run python scripts/shortcut_smoke.py --url "https://www.xiaohongshu.com/explore/<id>"
# Kiểm tra qua HTTPS công khai
uv run python scripts/shortcut_smoke.py --base-url "https://<node>.<tailnet>.ts.net" --url "https://www.xiaohongshu.com/explore/<id>"
```

**Bash (Linux/macOS):**
```bash
SHORTCUT_SMOKE_TOKEN="<token-cua-ban>" uv run python scripts/shortcut_smoke.py \
  --base-url "https://<node>.<tailnet>.ts.net" \
  --url "https://www.xiaohongshu.com/explore/<id>"
```

Script tự kiểm tra `GET /health` (`200`), từ chối token rỗng/sai (`401`), gửi `POST /api/v1/jobs?wait=15`, polling `202` -> `ready`, tải Bearer (`200`), `Range` (`206`) và `?dl=<ticket>` (`200`) mà không in secret ra màn hình.

---

## Bước 4: Dựng iOS Shortcut từng bước trên iPhone

Do iOS 15+ chặn file `.shortcut` chưa ký, hãy dựng phím tắt **1 lần duy nhất** trong ứng dụng **Shortcuts / Phím tắt** trên iPhone (sau đó chia sẻ bằng iCloud Link).

### 4.1 Cấu hình Phím tắt & Câu hỏi khi nhập
Mở chi tiết phím tắt (biểu tượng `ⓘ` hoặc mũi tên cạnh tên phím tắt):
1. Bật **Show in Share Sheet / Hiển thị trong Bảng chia sẻ** → mục *Receives / Nhận*: chỉ giữ **`URLs`** và **`Text / Văn bản`**.
2. Vào **Setup / Thiết lập → Import Questions / Câu hỏi khi nhập**, thêm 2 câu hỏi:
   - **Câu hỏi 1 — `Server URL`**: Kiểu `Text`, ví dụ `https://<node>.<tailnet>.ts.net` (**không** có dấu `/` ở cuối).
   - **Câu hỏi 2 — `Bearer Token`**: Kiểu `Text`, dán token đã tạo ở `/admin`.

### 4.2 Ghép 7 khối Action theo đúng thứ tự

1. **Giữ tiến trình sống khi chạy từ Share Sheet:**
   - Thêm action **Continue in Shortcuts App / Tiếp tục trong ứng dụng Phím tắt** ngay dòng đầu tiên (giúp không bị iOS tắt ngang do giới hạn RAM Share Sheet khi tải video/album lớn).

2. **Lấy link đầu vào (fallback sang Clipboard, không ghi đè Clipboard):**
   - **If / Nếu** `Shortcut Input` `has any value / có bất kỳ giá trị nào`:
     - **Set Variable / Đặt biến** `RawInput` = `Shortcut Input`
   - **Otherwise / Nếu không**:
     - **Get Clipboard / Lấy bảng nhớ tạm**
     - **Set Variable / Đặt biến** `RawInput` = `Clipboard`
   - **End If / Kết thúc Nếu**

3. **Gửi job tải xuống (`POST /api/v1/jobs?wait=15`):**
   - Thêm **Get Contents of URL / Lấy nội dung của URL**:
     - **URL:** `<Server URL>/api/v1/jobs?wait=15`
     - **Method / Phương thức:** `POST`
     - **Headers / Tiêu đề:**
       - `Authorization`: `Bearer <Bearer Token>`
       - `Content-Type`: `application/json`
     - **Request Body / Phần thân yêu cầu:** `JSON` → thêm key `text` kiểu `Text` = `RawInput`
   - **Set Variable / Đặt biến** `Job` = `Contents of URL`

4. **Kiểm tra lỗi trả về ngay lập tức:**
   - **Get Dictionary Value / Lấy giá trị từ điển** khóa `job_id` trong `Job` → **Set Variable** `JobId`
   - **If / Nếu** `JobId` `does not have any value / không có giá trị nào`:
     - **Get Dictionary Value** khóa `message` trong `Job`
     - **Show Alert / Hiển thị cảnh báo** (Tiêu đề: `Tải thất bại`, Nội dung: `Dictionary Value`)
     - **Stop This Shortcut / Dừng phím tắt này**
   - **End If**
   *(Mẹo: kiểm tra theo `job_id` giúp tránh lỗi ép kiểu boolean/text cho trường `ok` trong iOS Shortcuts).*

5. **Vòng lặp chờ khi job đang `queued` / `running` (`202`):**
   - **Get Dictionary Value** khóa `status` trong `Job` → **Set Variable** `Status`
   - **Repeat / Lặp lại** `20` lần:
     - **If / Nếu** `Status` `is / là` `ready`: *(để trống)*
     - **Otherwise / Nếu không**:
       - **If / Nếu** `Status` `is / là` `failed`: *(để trống)*
       - **Otherwise / Nếu không**:
         - **Wait / Đợi** `3` giây
         - **Get Contents of URL**: `GET <Server URL>/api/v1/jobs/<JobId>` (Header `Authorization`: `Bearer <Bearer Token>`) → **Set Variable** `Job`
         - **Get Dictionary Value** khóa `status` trong `Job` → **Set Variable** `Status`
       - **End If**
     - **End If**
   - **End Repeat**
   - **If / Nếu** `Status` `is not / không phải là` `ready`:
     - **Get Dictionary Value** khóa `message` trong `Job`
     - **Show Alert** (`Tải thất bại`, `Dictionary Value`) → **Stop This Shortcut**
   - **End If**

6. **Lưu từng ảnh/video (`Repeat with Each` qua `items`):**
   - **Get Dictionary Value** khóa `items` trong `Job`
   - **Repeat with Each / Lặp lại với từng mục** trong `Dictionary Value`:
     - **Get Dictionary Value** khóa `save_target` trong `Repeat Item` → **Set Variable** `Target`
     - **If / Nếu** `Target` `is / là` `photos`:
       - **Get Dictionary Value** khóa `download_path` trong `Repeat Item` → **Set Variable** `DlPath`
       - **Get Contents of URL**: `GET <Server URL><DlPath>` (Header `Authorization`: `Bearer <Bearer Token>`)
       - **Save to Photo Album / Lưu vào Album ảnh** → Album `Recents / Gần đây`
     - **Otherwise / Nếu không** (`files`, > 250 MB):
       - **Get Dictionary Value** khóa `ticket_download_path` trong `Repeat Item` → **Set Variable** `TicketPath`
       - **Open URLs / Mở URL**: `<Server URL><TicketPath>` *(Safari/Files sẽ tải bằng `?dl=` ticket ngắn hạn mà không lộ Bearer token trong URL)*
     - **End If**
   - **End Repeat**

7. **Thông báo hoàn tất:**
   - **Count / Đếm** `Items` trong `Job` → **Set Variable** `ItemCount`
   - **Show Notification / Hiển thị thông báo**: `Đã lưu <ItemCount> mục từ ParseHubBot.`

---

## Bước 5: Cách sử dụng & chia sẻ cho bạn bè

- **Từ app mạng xã hội (TikTok, Xiaohongshu, Douyin, Instagram, X, Facebook, YouTube…):** Bấm **Share / Chia sẻ** → chọn tên phím tắt của bạn trong Share Sheet → iOS tự nhảy sang Shortcuts, tải và lưu vào **Ảnh**.
- **Từ Widget / Action Button / Back Tap:** Copy link video/ảnh rồi bấm phím tắt, shortcut tự lấy link từ Clipboard mà không làm mất nội dung Clipboard.
- **Lần chạy đầu tiên:** Bấm **Always Allow / Luôn cho phép** khi iOS hỏi quyền gửi dữ liệu tới domain `.ts.net` và quyền thêm ảnh vào **Photos**.
- **Chia sẻ cho bạn bè:** Vào phím tắt → **Share / Chia sẻ → Copy iCloud Link**. Tạo một token riêng cho bạn bè trong `/admin`, gửi link iCloud kèm `Server URL` và token đó — khi họ bấm **Add Shortcut**, iOS sẽ hiện 2 ô Import Questions để dán vào dùng ngay.

---

## Bảng xử lý lỗi thường gặp

| Mã HTTP / Hiện tượng | Nguyên nhân | Cách xử lý |
|---|---|---|
| `401 Unauthorized` | Token sai, chưa dán, hoặc đã bị xóa trong `/admin` | Kiểm tra lại `Bearer Token` hoặc cấp token mới ở `/admin` |
| `404 Not Found` | Job quá hạn **10 phút** (spool tạm đã bị dọn) | Gửi lại link để tạo job mới |
| `413 Payload Too Large` | Bài vượt quá `30` items, `500 MB`/file hoặc `2 GB` spool | Chọn bài có dung lượng nhỏ hơn |
| `422 Unprocessable` | Link không hỗ trợ hoặc bài chỉ có chữ / chỉ có nhạc | Kiểm tra lại URL nguồn hỗ trợ bởi ParseHubBot |
| `429 Rate Limited` | Vượt `10 req/phút/token` hoặc `20 req/phút/IP` | Chờ hết thời gian `Retry-After` rồi thử lại |
| `502` / `503` | Cookie nền tảng hết hạn, lỗi mạng nguồn hoặc bot chưa có token | Kiểm tra `/admin` xem cảnh báo Cookie/Proxy hoặc thử lại sau |
