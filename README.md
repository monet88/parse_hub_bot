<div align="center">

# 🔗 ParseHubBot

**Bot Telegram tự host, riêng tư giúp phân tích & tải nội dung đa nền tảng**

<p align="center">
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/License-MIT-5D6D7E?style=flat-square" alt="License">
  </a>
  <a href="https://www.python.org/">
    <img src="https://img.shields.io/badge/Python-3.12+-blue?style=flat-square&logo=python&logoColor=white" alt="Python">
  </a>
  <a href="https://github.com/astral-sh/uv">
    <img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json&style=flat-square" alt="uv">
  </a>
</p>

Tiếng Việt |
[English](README.en.md)

[**📚 Thư viện lõi ParseHub**](https://github.com/z-mio/ParseHub) ·
[**🐛 Báo lỗi / Issue**](https://github.com/monet88/parse_hub_bot/issues)

</div>

---

## 📌 Giới thiệu (About)

`monet88/parse_hub_bot` là nhánh fork tự host, dùng riêng từ [Parse_Hub_Bot](https://github.com/z-mio/Parse_Hub_Bot) xây dựng trên thư viện lõi [ParseHub](https://github.com/z-mio/ParseHub). Dự án được tùy biến cho nhu cầu cá nhân hoặc nhóm nhỏ có danh sách cho phép, bổ sung kiểm soát truy cập mặc định từ chối (`ALLOWED_USER_IDS` + quản lý danh sách người dùng trực tiếp qua `/admin`), bộ tải Facebook video/Reels độc lập dùng `yt-dlp`, lệnh `/help` kèm hướng dẫn quản trị trong chat riêng, bản dịch đầy đủ tiếng Anh & tiếng Việt (bao gồm `/admin`), và tiện ích Chrome đồng bộ cookie nội bộ không cần cấu hình cho Facebook, Threads và Instagram.

## ✨ Tính năng nổi bật

- 🎬 **Phân tích đa nền tảng** — Hỗ trợ hơn 20 nền tảng phổ biến gồm Douyin, TikTok, Xiaohongshu, Facebook video/Reels,
  Instagram, Threads, Bilibili, YouTube...; Facebook dùng bộ tải `yt-dlp` riêng (tự xử lý link rút gọn/chia sẻ, cô lập
  cookie theo `.facebook.com` và xuất chuẩn H.264/MP4)
- 🔐 **Danh sách cho phép & cô lập cache theo người dùng** — Quản lý người dùng qua `ALLOWED_USER_IDS` và bảng `/admin`
  (nhập hàng loạt ID số hoặc chuyển tiếp tin nhắn, áp dụng ngay không cần khởi động lại); cache và chống trùng tác vụ
  cô lập theo `(user_id, canonical_url)`
- 📖 **Lệnh `/help` & giao diện Anh/Việt đầy đủ** — Menu lệnh Telegram có sẵn `/help`, tự động hiển thị hướng dẫn
  thêm/xóa người dùng cho quản trị viên trong chat riêng; hỗ trợ đầy đủ tiếng Anh (`en-us`, mặc định) và tiếng Việt
  (`vi-vn`) cho toàn bộ giao diện kể cả `/admin`
- 🔄 **Đồng bộ cookie Chrome nội bộ (không cần cấu hình)** — Tiện ích Chrome MV3 (`extension/cookie-sync/`) tự đồng bộ
  cookie phiên đăng nhập Facebook, Threads và Instagram (Story/Highlight) tới cổng nội bộ `127.0.0.1:8787` sau khi xác thực metadata
- 📱 **API tải xuống cho iOS Shortcut** — Cổng HTTP xác thực bằng token (`127.0.0.1:8788`, kết nối ngoài qua Tailscale Funnel) giúp lưu ảnh/video trực tiếp vào iOS Photos; xem [hướng dẫn cài đặt iOS Shortcut](docs/guides/ios-shortcut-setup.vi.md)
- ⚡ **Chế độ nội tuyến (inline) & khách (guest)** — Gõ `@BotUsername <liên kết>` trong bất kỳ đoạn chat nào (mọi kết
  quả nội tuyến đặt `is_personal=True`; cần bật `/setinline` và `/setinlinefeedback` tại `@BotFather`) hoặc nhắc
  `@BotUsername` để phân tích
- 🖼️ **Tối ưu hiển thị Telegram & tự dọn tệp tạm** — Tự động chuyển mã, cắt ảnh dài, chia nhỏ video lớn và tự xóa tệp
  tạm sau khi tải lên Telegram; mặc định gọn gàng (tự xóa link gốc, ẩn tiêu đề/mô tả) kèm nút nhanh
  `Tải chất lượng cao nhất` (có kiểm tra hạn link trực tiếp) và `URL gốc`
- 📦 **Nhiều chế độ tải** — Xem trực tiếp (`/jx`), tệp gốc không nén (`/raw`), đóng gói ZIP (`/zip`), bỏ qua cache (`/jxjx`)
- 🐳 **Triển khai bằng Docker** — Chạy gọn với `docker compose up -d --build` (`restart: unless-stopped`, volume riêng
  cho `data`/`logs`, cookie sync chỉ mở trên `127.0.0.1`), chạy trên VPS theo [hướng dẫn triển khai VPS](docs/guides/vps-deployment.md) hoặc kéo image GHCR chạy ngay

## 📦 Các nền tảng hỗ trợ

| Nền tảng            | Video | Ảnh / Bài viết | Khác                                        |
|---------------------|:-----:|:--------------:|---------------------------------------------|
| **Twitter / X**     |  ✅   |       ✅       | 📝 Bài viết                                 |
| **Instagram**       |  ✅   |       ✅       |                                             |
| **YouTube**         |  ✅   |                | 🎵 Âm nhạc                                  |
| **Facebook**        |  ✅   |                |                                             |
| **Threads**         |  ✅   |       ✅       |                                             |
| **Bilibili**        |  ✅   |                | 📝 Bài đăng, 🎵 Âm nhạc                     |
| **Douyin**          |  ✅   |       ✅       | ☀️ Khoảnh khắc                              |
| **TikTok**          |  ✅   |       ✅       |                                             |
| **Weibo**           |  ✅   |       ✅       |                                             |
| **Xiaohongshu**     |  ✅   |       ✅       |                                             |
| **Tieba**           |  ✅   |       ✅       |                                             |
| **WeChat OA**       |       |       ✅       |                                             |
| **WeChat Channels** |  ✅   |                |                                             |
| **Kuaishou**        |  ✅   |       ✅       |                                             |
| **Coolapk**         |       |       ✅       |                                             |
| **Pipixia**         |  ✅   |       ✅       |                                             |
| **Zuiyou**          |  ✅   |       ✅       |                                             |
| **Xiaoheihe**       |  ✅   |       ✅       |                                             |
| **Snapchat**        |  ✅   |                |                                             |
| **Zhihu**           |  ✅   |       ✅       | 🐶 Hỏi đáp, chuyên mục, vòng tròn, Daily    |
| **Douban**          |  ✅   |       ✅       | 👥 Chủ đề nhóm                              |
| **Bangumi**         |       |       ✅       | 💬 Thảo luận, nhật ký, chủ đề nhóm          |
| **Toutiao**         |  ✅   |       ✅       | 📰 Bài viết, Weitoutiao                     |
| **Medium**          |  ✅   |       ✅       | 📰 Bài viết                                 |
| **Jandan**          |       |       ✅       | 📰 Bài viết, 💬 Chủ đề                      |

## 🚀 Khởi chạy nhanh

### 🐳 Chạy bằng Docker Compose (khuyên dùng)

Build và chạy trực tiếp từ `docker-compose.yaml` trong repo:

```bash
cp .env.exa .env   # Điền API_ID, API_HASH, BOT_TOKEN, ADMIN_IDS
docker compose up -d --build
```

Hoặc chạy trực tiếp từ image GHCR:

```bash
mkdir parse_hub_bot && cd parse_hub_bot

docker run -d \
  --restart=unless-stopped \
  -p 127.0.0.1:8787:8787 \
  -e API_ID=YOUR_API_ID \
  -e API_HASH=YOUR_API_HASH \
  -e BOT_TOKEN=YOUR_BOT_TOKEN \
  -e ADMIN_IDS=YOUR_TG_USER_ID \
  -v ./logs:/app/logs \
  -v ./data:/app/data \
  --name parse-hub-bot \
  ghcr.io/monet88/parse_hub_bot:latest \
  python bot.py --cookie-sync-bind-all
```

### 💻 Chạy trực tiếp từ mã nguồn

```bash
uv sync
uv run bot.py
```

---

## ⚙️ Cấu hình

- **Biến môi trường (`.env`):** Cấu hình cơ bản bắt buộc
- **Cấu hình nền tảng (tùy chọn):** Proxy và Cookie riêng cho từng nền tảng

### 📝 Biến môi trường

```dotenv
# ✅ Bắt buộc
API_ID=        # Telegram API ID, lấy tại https://my.telegram.org
API_HASH=      # Telegram API Hash, lấy cùng trang trên
BOT_TOKEN=     # Token Bot tạo từ @BotFather

# 🔲 Tùy chọn
BOT_PROXY=     # Proxy để Bot kết nối Telegram, VD: http://127.0.0.1:7890
ADMIN_IDS=     # ID số Telegram của quản trị viên, ngăn cách bằng dấu phẩy, VD: 123456789,987654321
               # Quản trị viên dùng /admin trong chat riêng để cấu hình nền tảng, thêm người dùng và nhận cảnh báo cookie lỗi
ALLOWED_USER_IDS= # Danh sách ID số Telegram được phép dùng bot (phân tích, inline, guest, cài đặt cá nhân)
                  # Tự gộp với danh sách quản lý qua /admin lưu tại data/config/access.yaml
                  # Nếu cả hai đều trống sẽ mặc định dùng ADMIN_IDS; trống toàn bộ sẽ từ chối mọi yêu cầu
                  # Quyền ADMIN_IDS chỉ mở bảng /admin, không tự vượt qua danh sách ALLOWED_USER_IDS nếu danh sách này đã có ID
```

> 💡 Để dùng chế độ nội tuyến (`@BotUsername <liên kết>`), hãy bật cả `/setinline` và `/setinlinefeedback` (`Enabled`) cho bot trong `@BotFather`.

### 🌐 Quản trị nền tảng & quyền truy cập (`/admin`)

Cấu hình **proxy**, **cookie** theo từng nền tảng và quản lý **người dùng được phép** ngay trên Telegram qua lệnh
`/admin` — mọi thay đổi có hiệu lực ngay, không cần khởi động lại bot. Quản trị viên cũng có thể gõ `/help` trong
chat riêng để xem nhanh các bước thêm/gỡ người dùng.

#### 🛠️ Thao tác trực tuyến

1. Điền `ADMIN_IDS` trong tệp `.env`
2. Gửi `/admin` trong đoạn chat riêng với Bot để mở bảng quản trị

- **Người dùng được phép (`👥 Người dùng được phép`)** — Xem danh sách hiện tại, bấm `＋ Thêm người dùng` rồi gửi ID
  số hàng loạt (ngăn cách bằng dấu phẩy, khoảng trắng hoặc xuống dòng) hoặc chuyển tiếp 1 tin nhắn của người đó; chọn
  và xóa người dùng thêm từ bảng quản trị ngay lập tức (lưu nguyên tử vào `data/config/access.yaml`)
- **Proxy mặc định toàn cục** — Thiết lập nhóm proxy mặc định cho phân tích và tải xuống
- **Cấu hình nền tảng** — Chọn chế độ proxy riêng cho từng nền tảng (toàn cục / dùng riêng / trực tiếp), quản lý proxy
  riêng và cookie
- **Kiểm tra một chạm** — Kiểm tra kết nối proxy; gửi 1 liên kết để test lần lượt các cookie đã chọn (hỗ trợ cả link
  rút gọn/chia sẻ Facebook)
- **Cảnh báo cookie hết hạn** — Tự gửi cảnh báo cho quản trị viên khi một cookie lỗi liên tiếp 3 lần, kèm nút thay
  cookie và thử lại link gốc (mọi nhật ký và thông báo lỗi đều tự che cookie và mật khẩu proxy)
- **Xuất / Nhập cấu hình** — Sao lưu toàn bộ cấu hình nền tảng hoặc dán/gửi tệp YAML để thay thế; nếu sửa tay
  `platform_config.yaml` hay `access.yaml`, bấm **Tải lại cấu hình** để áp dụng

### 🔀 Thứ tự ưu tiên Proxy

Cả proxy phân tích và proxy tải xuống đều áp dụng cùng thứ tự ưu tiên:

```
Tắt proxy (disable_*_proxy: true)
  ↓ nếu không tắt
Proxy riêng của nền tảng (parser_proxies / downloader_proxies)
  ↓ nếu chưa cấu hình
Proxy mặc định toàn cục (default_parser_proxies / default_downloader_proxies)
  ↓ nếu chưa cấu hình
Kết nối trực tiếp (không dùng proxy)
```

> 💡 Khi có nhiều địa chỉ trong cùng nhóm proxy, bot sẽ **chọn ngẫu nhiên** một địa chỉ cho mỗi lượt gửi yêu cầu.

### 🍪 Các nền tảng hỗ trợ Cookie

- `Facebook` (video / Reels qua bộ tải `yt-dlp` riêng dùng cookie phạm vi `.facebook.com`)
- `Twitter / X`
- `Instagram`
- `Threads`
- `YouTube`
- `Bilibili`
- `Douyin`
- `TikTok`
- `Kuaishou`
- `Xiaohongshu`
- `Zhihu`
- `Douban`
- `WeChat Channels` (dùng cookie sau khi đăng nhập Tencent Yuanbao `yuanbao.tencent.com`)

### 🔄 Đồng bộ Cookie bằng tiện ích Chrome

Cookie của **Facebook**, **Threads** và **Instagram** (Story/Highlight) có thể đồng bộ tự động bằng tiện ích Chrome MV3 chưa đóng gói tại thư mục
`extension/cookie-sync/`. Tiện ích đọc cookie phiên từ hồ sơ Chrome đã đăng nhập của bạn rồi gửi tới cổng nội bộ của
bot; chỉ khi xác thực thành công, bot mới cập nhật lại nhóm cookie của nền tảng tương ứng trong
`data/config/platform_config.yaml`. Cổng đồng bộ tự bật khi bot chạy, không cần token, không cần cấu hình cổng hay tùy
chỉnh gì trên tiện ích — chỉ cần nạp tiện ích một lần.

Khi một nền tảng đã có cookie nhưng gặp lỗi do hết hạn phiên (lỗi yêu cầu đăng nhập/xác thực trên Facebook, lỗi
phân tích khi có cookie trên Threads, hoặc lỗi Story/Highlight trên Instagram), bot tự ưu tiên dùng lại đúng link lỗi
gần nhất để xác thực cookie mới (bao gồm link rút gọn/chia sẻ Facebook). Khi mới cài hoặc mới khởi động lại chưa có
link lỗi, cả ba nền tảng đều tự fallback sang kiểm tra phiên đăng nhập chuẩn (có thể đặt thêm `COOKIE_SYNC_TEST_URLS`
tùy chọn bên dưới nếu muốn ép kiểm tra bằng một link nội dung cụ thể).

#### Cách dùng

1. Khởi chạy Bot (xem mục Khởi chạy bên dưới). Khi bot lên xong, cổng đồng bộ tự lắng nghe tại `127.0.0.1:8787`.
2. Trên Chrome mở `chrome://extensions`, bật **Chế độ dành cho nhà phát triển (Developer mode)**, bấm **Tải tiện ích đã giải nén (Load unpacked)** và chọn thư mục `extension/cookie-sync/` (chỉ cần nạp 1 lần).
3. Bấm biểu tượng tiện ích trên thanh công cụ rồi bấm **Sync now**. Tiện ích cố định gửi về `http://127.0.0.1:8787/cookie-sync`, không cần điền cài đặt nào.

#### Chế độ khởi chạy

- **Chạy trực tiếp (`uv run bot.py`):** Cổng đồng bộ tự lắng nghe tại `127.0.0.1:8787`. Cổng `8787` trên loopback phải trống; nếu bị chiếm, bot sẽ dừng khởi động và dọn sạch tài nguyên đã mở.
- **Docker Compose (khuyên dùng):** Chạy `docker compose up -d --build`. Tệp `docker-compose.yaml` truyền cờ `--cookie-sync-bind-all` để tiến trình trong container nghe trên `0.0.0.0` cho Docker forward, nhưng chỉ xuất ra máy chủ tại `127.0.0.1:8787:8787`, không lộ ra mạng LAN hay Internet.
- **`docker run`:** Thêm `-p 127.0.0.1:8787:8787` và chạy `python bot.py --cookie-sync-bind-all` sau tên image.

> 🔒 Biên bảo mật cục bộ: tính năng đồng bộ cookie thiết kế cho 1 chủ sở hữu trên cùng máy cục bộ, chỉ mở trên loopback `127.0.0.1:8787` và không dùng token. Cổng vẫn kiểm tra `Host`/`Origin`, giới hạn chặt kích thước header/body, kiểm tra cấu trúc cookie phiên bắt buộc và xác thực chỉ đọc metadata trước khi ghi đè. Tuyệt đối không mở cổng này ra `0.0.0.0`, Internet hay reverse proxy.

#### Tùy chọn: Link xác thực (`COOKIE_SYNC_TEST_URLS`)

Trong quá trình sử dụng bình thường có thể để trống `COOKIE_SYNC_TEST_URLS`: ngay khi bot ghi nhận một lần lỗi do cookie, lượt xác thực sẽ tự dùng lại link lỗi gần nhất đó, còn lúc mới cài hoặc mới khởi động lại thì tự kiểm tra trực tiếp phiên đăng nhập. Nếu muốn ép xác thực bằng một link nội dung cụ thể, hãy cấu hình JSON ánh xạ `platform_id -> URL` trong `.env` (ví dụ `'{"facebook":"https://www.facebook.com/...","threads":"https://www.threads.com/@user/post/...","instagram":"https://www.instagram.com/stories/..."}'`). URL phải trỏ tới nội dung thật cần đăng nhập; với Threads phải dùng đầy đủ `https://www.threads.com/...` hoặc `https://threads.com/...` (không nhận `threads.net` hoặc thiếu `https://`), còn Instagram chỉ nhận link Story hoặc Highlight.

#### Cơ chế xác thực, dự phòng & giới hạn

- Chỉ khi xác thực đạt, cookie mới mới thay thế nhóm cookie cũ; nếu thất bại hoặc chưa cấu hình xác thực, cookie cũ được giữ nguyên và popup chỉ hiển thị kết quả đã che thông tin nhạy cảm. Đồng bộ cookie không bao giờ sửa `data/config/access.yaml`, proxy hay các nền tảng khác.
- Cách dự phòng thủ công giữ nguyên: luôn có thể thay cookie và bấm kiểm tra trực tiếp trong `/admin`; cảnh báo lỗi cookie vẫn gửi sau 3 lần lỗi liên tiếp.
- Đồng bộ tự động chỉ gửi khi dữ liệu cookie trên Chrome thay đổi; nếu bạn thay đổi cấu hình phía bot trong khi cookie Chrome không đổi, bấm **Sync now** một lần để đẩy lại.
- Tiện ích chỉ sao chép phiên đang đăng nhập trên Chrome, không tự đăng nhập lại khi phiên trình duyệt hết hạn. Khi Chrome đóng, đồng bộ tạm dừng và tự bù khi mở lại; tiện ích cũng tự chạy khi cookie đổi (debounce ~4 giây) và định kỳ mỗi 5 phút.

<details>
<summary>📄 Chỉnh sửa tệp cấu hình thủ công</summary>

Tệp cấu hình nền tảng nằm tại `data/config/platform_config.yaml` (danh sách người dùng thêm từ bảng quản trị nằm tại
`data/config/access.yaml` với dạng `allowed_user_ids: [123456789]`). Sau khi chỉnh tay, bấm **Tải lại cấu hình** trong
`/admin` hoặc khởi động lại bot để áp dụng.

```yaml
# ═══════════════════════ Proxy mặc định toàn cục ═══════════════════════
# Nền tảng không cấu hình proxy riêng sẽ dùng proxy tại đây.
# Có thể điền 1 địa chỉ (chuỗi) hoặc danh sách (chọn ngẫu nhiên).
# Hỗ trợ: http://, https://, socks5://, socks5h://

default_parser_proxies: http://127.0.0.1:7890        # Proxy phân tích (đơn)
default_downloader_proxies: # Proxy tải xuống (nhóm)
  - http://127.0.0.1:7890
  - http://127.0.0.1:7891

# ═══════════════════════ Cấu hình từng nền tảng ═══════════════════════
platforms:
  <platform_id>: # Mã nền tảng, xem bảng bên dưới
    disable_parser_proxy: false          # Tắt proxy phân tích (kết nối trực tiếp)
    disable_downloader_proxy: false      # Tắt proxy tải xuống (kết nối trực tiếp)
    parser_proxies: # Nhóm proxy phân tích riêng
      - http://proxy1:port
    downloader_proxies: # Nhóm proxy tải xuống riêng
      - http://proxy2:port
    cookies: # Danh sách Cookie của nền tảng (chọn ngẫu nhiên)
      - "cookie_string_1"
      - "cookie_string_2"
```

#### 🔑 Danh sách mã nền tảng (`platform_id`)

| Mã nền tảng       | Nền tảng        | Mã nền tảng | Nền tảng    |
|:------------------|:----------------|:------------|:------------|
| `twitter`         | Twitter / X     | `instagram` | Instagram   |
| `youtube`         | YouTube         | `facebook`  | Facebook    |
| `threads`         | Threads         | `bilibili`  | Bilibili    |
| `douyin`          | Douyin          | `tiktok`    | TikTok      |
| `weibo`           | Weibo           | `xhs`       | Xiaohongshu |
| `tieba`           | Baidu Tieba     | `weixin`    | WeChat OA   |
| `weixin_channels` | WeChat Channels | `kuaishou`  | Kuaishou    |
| `coolapk`         | Coolapk         | `pipix`     | Pipixia     |
| `zuiyou`          | Zuiyou          | `xiaoheihe` | Xiaoheihe   |
| `snapchat`        | Snapchat        | `zhihu`     | Zhihu       |
| `douban`          | Douban          | `bangumi`   | Bangumi     |
| `toutiao`         | Toutiao         | `medium`    | Medium      |
| `jandan`          | Jandan          |             |             |

#### 📌 Ví dụ cấu hình

##### Ví dụ 1: Nền tảng nội địa kết nối trực tiếp, nền tảng quốc tế qua proxy

```yaml
default_parser_proxies: http://127.0.0.1:7890
default_downloader_proxies: http://127.0.0.1:7890

platforms:
  bilibili:
    disable_parser_proxy: true
    disable_downloader_proxy: true
  douyin:
    disable_parser_proxy: true
    disable_downloader_proxy: true
  xhs:
    disable_parser_proxy: true
    disable_downloader_proxy: true
```

##### Ví dụ 2: Gắn Cookie cho Twitter và dùng proxy toàn cục

```yaml
default_parser_proxies: http://127.0.0.1:7890
default_downloader_proxies: http://127.0.0.1:7890

platforms:
  twitter:
    cookies:
      - "auth_token=your_token_here; ct0=your_ct0_here"
```

##### Ví dụ 3: Dùng nhóm proxy riêng cho YouTube

```yaml
platforms:
  youtube:
    parser_proxies:
      - http://proxy-us-1:8080
      - http://proxy-us-2:8080
      - http://proxy-eu-1:8080
    downloader_proxies:
      - http://proxy-us-1:8080
      - http://proxy-eu-1:8080
```

##### Ví dụ 4: Xoay vòng nhiều Cookie Bilibili, phân tích trực tiếp, tải qua proxy

```yaml
platforms:
  bilibili:
    disable_parser_proxy: true
    downloader_proxies:
      - http://127.0.0.1:7890
    cookies:
      - "SESSDATA=xxx; bili_jct=xxx; buvid3=xxx"
      - "SESSDATA=yyy; bili_jct=yyy; buvid3=yyy"
```

</details>

## 🤝 Đóng góp & phát triển

- Theo dõi vấn đề và thay đổi của bot tại [monet88/parse_hub_bot/issues](https://github.com/monet88/parse_hub_bot/issues).
- Các vấn đề thuộc thư viện phân tích lõi xem tại [ParseHub](https://github.com/z-mio/ParseHub).
- Khi báo lỗi, vui lòng gửi kèm URL gặp lỗi và đoạn log đã che thông tin nhạy cảm.

### Kiểm tra cục bộ trước khi gửi mã

Sau khi chạy `uv sync`, chạy đầy đủ bộ kiểm tra:

```bash
uv run python scripts/check.py
```

Lệnh này chạy `ruff check`, `mypy`, `pytest`, bộ test `node --test` của tiện ích Chrome và kiểm tra hợp đồng Docker Compose (đã che bí mật). Khi `.env` chứa khóa thật, dùng `uv run python scripts/check_compose.py` thay vì in trực tiếp `docker compose config`.

## 📄 Giấy phép

Dự án phát hành theo giấy phép [MIT License](LICENSE).
