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
- **Phân luồng lưu trên iOS:** File `<= 250 MB` (`save_target: "photos"`) tải qua `ticket_download_path` (`?dl=<ticket>`) và lưu thẳng vào **Ảnh (Photos)** mà không cần gắn lại Header `Authorization`; file `> 250 MB` (`save_target: "files"`) mở qua `?dl=<ticket>` trên Safari/Files để tránh tràn RAM ứng dụng Phím tắt.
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

> **Cách nhanh (cài file `.shortcut` đã ký sẵn):**
> - Trên máy tính, chạy `uv run python scripts/build_ios_shortcut.py --sign` (tạo `dist/ParseHubBot.shortcut` chuẩn `AEA1` qua HubSign, chỉ chứa placeholder), hoặc tải từ **GitHub Actions → `iOS Shortcut Build & Sign`** (hoặc tab **Releases**).
> - Gửi `ParseHubBot.shortcut` sang iPhone (Saved Messages / iCloud Drive / Tệp) và chạm để thêm: iOS sẽ tự hỏi **`Server URL`** và **`Bearer Token`** qua Import Questions.
> - **Lưu ý HubSign:** `scripts/build_ios_shortcut.py --sign` tự động thử lại 1 lần khi HubSign (`hubsign.routinehub.services/sign`) bị timeout hoặc lỗi 5xx tạm thời. Nếu cả 2 lần đều timeout, hãy chạy lại lệnh trên máy hoặc bấm **Re-run failed jobs** trên GitHub Actions. Chỉ đặt secret `ROUTINEHUB_API_KEY` khi bạn có key HubSign hợp lệ (key không hợp lệ sẽ trả `401` từ `routinehub.co/api/v1/sign-shortcut`).

Nếu muốn tự ghép thủ công trong ứng dụng **Shortcuts / Phím tắt** trên iPhone, làm theo các bước dưới đây:

### 4.1 Bật Share Sheet & nhận Clipboard tự động
Tạo **Phím tắt mới**, bấm nút **`ⓘ`** (hoặc mũi tên cạnh tên phím tắt) → bật **Show in Share Sheet / Hiển thị trong Bảng chia sẻ** → **Done / Xong**. Trên khối **`Receive ... from Share Sheet / Nhận ... từ Bảng chia sẻ`** vừa hiện ra ở đầu luồng:
- Chạm danh sách loại đầu vào → chỉ giữ **`URLs`** và **`Text / Văn bản`**.
- Chạm **`If there's no input: Continue / Nếu không có đầu vào: Tiếp tục`** → đổi thành **`Get Clipboard / Lấy bảng nhớ tạm`**.
*(Nhờ vậy, biến **Shortcut Input / Đầu vào phím tắt** sẽ tự chứa link từ Share Sheet hoặc Clipboard mà không cần thêm khối `If/Otherwise` thủ công.)*

### 4.2 Ghép các Action theo đúng thứ tự

1. **Giữ tiến trình sống khi chạy từ Share Sheet:**
   - Thêm **Continue in Shortcuts App / Tiếp tục trong ứng dụng Phím tắt** ngay dưới khối đầu vào (tránh bị iOS tắt ngang do giới hạn RAM Share Sheet khi tải video/album lớn).

2. **Khai báo `ServerURL` và `Token`:**
   - Thêm **Text / Văn bản**: nhập URL công khai của bạn (ví dụ `https://<node>.<tailnet>.ts.net`, **không** có dấu `/` ở cuối) → **Set Variable / Đặt biến** **`ServerURL`** = `Text`.
   - Thêm **Text / Văn bản**: dán token đã tạo ở `/admin` → **Set Variable / Đặt biến** **`Token`** = `Text`.

3. **Gửi job tải xuống (`POST /api/v1/jobs?wait=15`):**
   - Thêm **URL**: ghép biến **`ServerURL`** + `/api/v1/jobs?wait=15` *(viết dính liền, không dấu cách)*.
   - Thêm **Get Contents of URL / Lấy nội dung của URL**:
     - **URL:** biến **`URL`** vừa tạo ở trên.
     - Chạm **`>`** mở rộng:
       - **Method / Phương thức:** `POST`
       - **Headers / Tiêu đề:** thêm `Authorization` = `Bearer ` + biến **`Token`** *(đúng 1 dấu cách sau `Bearer`)*.
       - **Request Body / Nội dung yêu cầu:** `JSON` → thêm key `text` (kiểu `Text / Văn bản`) = **`Shortcut Input / Đầu vào phím tắt`**.
   - Thêm **Get Dictionary from Input / Nhận từ điển từ đầu vào** (`Contents of URL`) → **Set Variable** **`Job`** = `Dictionary`.

4. **Tách `job_id`, `status` qua `Text` và kiểm tra lỗi trả về ngay:**
   - **Get Dictionary Value / Lấy giá trị từ điển** khóa `job_id` trong **`Job`** → **Text / Văn bản** (`Dictionary Value`) → **Set Variable** **`JobId`** = `Text`.
   - **Get Dictionary Value / Lấy giá trị từ điển** khóa `status` trong **`Job`** → **Text / Văn bản** (`Dictionary Value`) → **Set Variable** **`Status`** = `Text`.
   - *(Đẩy qua `Text` trước khi đặt biến giúp `If` trên iOS luôn nhận đúng kiểu chuỗi, không bị lỗi trống chip điều kiện).*
   - **If / Nếu** **`JobId`** **`does not have any value / không có bất kỳ giá trị nào`**:
     - **Get Dictionary Value** khóa `message` trong **`Job`**
     - **Show Alert / Hiển thị cảnh báo** (Tiêu đề: `Download Failed`, Nội dung: `Dictionary Value`)
     - **Stop This Shortcut / Dừng phím tắt này**
   - **End If / Kết thúc nếu**

5. **Vòng lặp chờ khi job đang `queued` / `running` (`202`):**
   - **Repeat / Lặp lại** `20` lần:
     - **If / Nếu** **`Status`** **`is not / không phải là`** `ready`:
       - **If / Nếu** **`Status`** **`is not / không phải là`** `failed`:
         - **Wait / Đợi** `3` giây
         - **URL**: ghép **`ServerURL`** + `/api/v1/jobs/` + **`JobId`**
         - **Get Contents of URL**: chọn **`URL`** trên → chạm **`>`** đặt **Method** = `GET`, **Headers** thêm `Authorization` = `Bearer ` + **`Token`**
         - **Get Dictionary from Input / Nhận từ điển từ đầu vào** (`Contents of URL`) → **Set Variable** **`Job`** = `Dictionary`
         - **Get Dictionary Value** khóa `status` trong **`Job`** → **Text** (`Dictionary Value`) → **Set Variable** **`Status`** = `Text`
       - **End If**
     - **End If**
   - **End Repeat / Kết thúc lặp lại**
   - **If / Nếu** **`Status`** **`is not / không phải là`** `ready`:
     - **Get Dictionary Value** khóa `message` trong **`Job`**
     - **Show Alert** (`Download Failed`, `Dictionary Value`) → **Stop This Shortcut**
   - **End If**

6. **Đếm & lưu từng ảnh/video (`Repeat with Each` qua `Items`):**
   - **Get Dictionary Value** khóa `items` trong **`Job`** → **Set Variable** **`Items`** = `Dictionary Value`.
   - **Count / Đếm** **`Items / Mục`** trong **`Items`** → **Set Variable** **`ItemCount`** = `Count`.
   - **Repeat with Each / Lặp lại với từng mục** trong **`Items`**:
     - **Get Dictionary Value** khóa `save_target` trong **`Repeat Item / Mục lặp lại`** → **Text** (`Dictionary Value`) → **Set Variable** **`Target`** = `Text`.
     - **Get Dictionary Value** khóa `ticket_download_path` trong **`Repeat Item / Mục lặp lại`** → **Text** (`Dictionary Value`) → **Set Variable** **`DlPath`** = `Text`.
     - **URL**: ghép **`ServerURL`** + **`DlPath`** *(viết dính liền)*.
     - **If / Nếu** **`Target`** **`is / là`** `photos`:
       - **Get Contents of URL**: chọn **`URL`** trên *(GET mặc định, không cần Header `Authorization` vì đã có `?dl=<ticket>`)*
       - **Save to Photo Album / Lưu vào Album ảnh** (`Contents of URL`) → Album **`Recents / Gần đây`**
     - **Otherwise / Nếu không** (`files`, `> 250 MB`):
       - **Open URLs / Mở URL**: chọn **`URL`** trên *(Safari/Files sẽ tải trực tiếp bằng `?dl=` ticket ngắn hạn)*
     - **End If**
   - **End Repeat / Kết thúc lặp lại**

7. **Menu hoàn tất (mở thẳng Ảnh hoặc đóng):**
   - **Choose from Menu / Chọn từ menu** (Lời nhắc: `Đã lưu <ItemCount> mục.`, các mục: **`Mở Ảnh`**, **`Đóng`**):
     - Mục **`Mở Ảnh`**: **URL** (`photos-redirect://`) → **Open URLs / Mở URL** (`URL`).
     - Mục **`Đóng`**: **Nothing / Không làm gì**.
   - **End Menu / Kết thúc menu**

### 4.3 (Tùy chọn) Thêm Câu hỏi khi nhập để chia sẻ cho bạn bè
Sau khi dựng xong các khối trên: mở **`ⓘ` → Setup / Thiết lập → Import Questions / Câu hỏi khi nhập → Add New Question / Thêm câu hỏi mới**, lần lượt chọn nội dung của 2 khối **Text** ở bước 2 (`ServerURL` và `Token`). Khi bạn chia sẻ iCloud Link, iOS sẽ tự xóa giá trị riêng của bạn và hỏi người nhận điền thông tin của họ.

---

## Bước 5: Cách sử dụng & chia sẻ cho bạn bè

- **Từ app mạng xã hội (TikTok, Xiaohongshu, Douyin, Instagram, X, Facebook, YouTube…):** Bấm **Share / Chia sẻ** → chọn tên phím tắt của bạn trong Share Sheet → iOS tự nhảy sang Shortcuts, tải và lưu vào **Ảnh**.
- **Từ Widget / Action Button / Back Tap:** Copy link video/ảnh rồi bấm phím tắt, shortcut tự lấy link từ Clipboard mà không làm mất nội dung Clipboard.
- **Lần chạy đầu tiên:** Bấm **Always Allow / Luôn cho phép** khi iOS hỏi quyền gửi dữ liệu tới domain `.ts.net` và quyền thêm ảnh vào **Photos**.
- **Chia sẻ cho bạn bè:** Vào phím tắt → **Share / Chia sẻ → Copy iCloud Link**. Tạo một token riêng cho bạn bè trong `/admin`, gửi link iCloud kèm `ServerURL` và token đó — khi họ bấm **Add Shortcut**, iOS sẽ hiện 2 ô Import Questions (`ServerURL` và `Token`) để dán vào dùng ngay.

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
