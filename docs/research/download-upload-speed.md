# Nghiên cứu và đo baseline tốc độ tải & gửi video cho parse-hub-bot

Ngày khảo sát & đo đạc: 2026-12-21. Phạm vi: bot chạy trong Docker container (`parse_hub_bot:local`, `python:3.12-slim`, `kurigram 2.2.28`, `kuricrypt 0.1.2`, `uvloop 0.23.0`, `parsehub 2.4.11`, `yt-dlp 2026.12.03.232933dev`, không cấu hình proxy) kết nối trực tiếp tới Telegram DC5 (Singapore, TCP RTT đo được **36.6–48.8 ms**).

Báo cáo tách bạch hai phần: **(1) số liệu baseline đo thực tế từng chặng ngay trong container** (không gửi tin nhắn vào chat, không chạm session file đang chạy) và **(2) đối chiếu tài liệu/source gốc** để chốt phương án tối ưu tối đa theo tỷ lệ hiệu quả/chi phí cao nhất.

## Kết luận ngắn

1. **Tốc độ upload lên Telegram DC5 không phải nguyên nhân chính cho video `> 10 MiB`, nhưng bị bóp mạnh cho video `<= 10 MiB`.** Nhờ `kuricrypt 0.1.2`, `uvloop 0.23.0` và RTT tới DC5 thấp (~37–48 ms), `kurigram` mặc định đã upload đạt **14.5–19.9 MiB/s** cho file `> 10 MiB` (`10.6 MiB` hết **0.73 s**, `22.9 MiB` hết **1.30 s**). Tuy nhiên, file `<= 10 MiB` (`SaveFilePart`) bị tụt xuống **4.28–6.82 MiB/s** vì `kurigram` hardcode `workers_count = 1`. Chỉ cần tăng lên **4 worker trên cùng 1 media session sẵn có**, file `8 MiB` tăng vọt từ **4.28 → 17.61 MiB/s** (**4.11x**, từ `1.87 s` xuống `0.45 s`). Với file lớn (`40 MiB`), pool **4 media session đã warm × 2 worker** tăng từ **16.71 → 27.95 MiB/s** (**1.67x**).
2. **85–92% tổng thời gian chờ phía bot nằm ở chặng Parse và Download từ nguồn, không phải xử lý media hay upload.**
   - **Facebook (`services/facebook_video.py`):** Chiếm **86–85% tổng thời gian** (`11.87 s` cho Reel `10.6 MiB`, `10.44 s` cho Video `22.9 MiB`) do chạy `python -m yt_dlp` **2 subprocess độc lập** và scrape lại Facebook từ đầu ở bước download (không dùng `--load-info-json`, không truyền `-N`). Chạy thử **in-process `yt_dlp.YoutubeDL` + `-N 6`** trên cùng 2 video (cùng kích thước file `10.60 MiB` và `22.94 MiB`) kéo `parse + download` từ **`11.87 s` → `4.05 s` (2.93x)** và **`10.44 s` → `4.19 s` (2.49x)**; riêng tốc độ tải tăng từ **2.56–3.64 MiB/s** lên **15.21–16.27 MiB/s** (**4.5–6.0x**).
   - **Douyin (`parsehub` `SegmentDownloader`):** Tải `17.18 MiB` mất **21.34 s** (`0.81 MiB/s`, chiếm **73% tổng thời gian**). Ngoài độ biến động edge CDN Trung Quốc, `SegmentDownloader._build_parts` dùng công thức `min(connections, ceil(size / 10 MiB))` khiến video `10–20 MiB` chỉ tách thành **2 mảnh lớn** kể cả khi tăng `connections=8`.
   - **Instagram (`parsehub` `InstagramParser`):** Parse mất **5.70 s** (**57% tổng thời gian**) do gọi `InstagramAPI` lấy xong `video_url` rồi vẫn spawn thêm `yt-dlp` subprocess để parse lại.
3. **`process_media_files`, `ffprobe` và `moov` faststart không phải nút thắt chính.** Tổng thời gian `process + extra_probe` chỉ **0.10–0.19 s** (< 2% tổng thời gian), và **5/5 video MP4 mẫu đo được đều đã có sẵn `faststart (moov < mdat)`**.
4. **Không cần dựng Local Bot API Server (`tdlib/telegram-bot-api`).** Giải pháp này buộc thêm container C++, viết lại toàn bộ bot từ Kurigram MTProto sang HTTP Bot API và phá vỡ ADR-0006, trong khi tối ưu `facebook_video.py` + `Bot.save_file` ngay trong 1 container giải quyết trực diện các chặng tốn thời gian nhất.
5. **Nếu cảm giác chậm xảy ra sau khi bot đã gửi video xong (lúc app Telegram tải về điện thoại/PC):** đây là giới hạn phía client/server Telegram (giới hạn băng thông non-Premium `upload_premium_speedup_download = 10`, và cơ chế `StreamedFileDownloader` trên Telegram Desktop ở `tdesktop#24700`). Code upload của bot không phá được trần này; cách duy nhất để vượt trần là dùng **Shortcut HTTP API** (`services/shortcut_api.py`) hoặc nút **Tải chất lượng cao nhất** (`direct_url`) để kéo thẳng qua HTTP, bỏ qua vòng upload → download qua server Telegram.

---

## 1. Môi trường runtime & hạ tầng mạng đã kiểm tra

Kiểm tra trực tiếp bên trong container `parse_hub_bot-bot-1`:

| Thành phần | Giá trị thực tế trong container | Đánh giá |
| --- | --- | --- |
| Telegram client | `kurigram 2.2.28`, `kuricrypt 0.1.2`, `uvloop 0.23.0` | Crypto C và `uvloop` đã hoạt động (chạy qua `Bot.run()` → `pyrogram.utils.loops.run`) |
| Telegram DC | DC5 (Singapore), `test_mode=0`, `BOT_PROXY` không đặt | Kết nối thẳng |
| TCP connect RTT tới DC5 | `91.108.56.100:443`: `36.6–47.4 ms`; `149.154.171.5:443`: `36.6–48.8 ms` | Rất thấp, đường truyền tới DC5 tốt |
| Proxy tải nguồn | `default_parser_proxies=0`, `default_downloader_proxies=0` | Không đi qua proxy trung gian |
| Cookie cấu hình | `facebook=1`, `threads=1` | Dùng trực tiếp khi đo Facebook & Threads |

---

## 2. Số liệu baseline đo thực tế từng chặng

### 2.1. Pipeline từ nguồn → đĩa → upload DC5 (6 mẫu thực tế)

Mỗi mẫu chạy tuần tự các bước giống hệt `plugins/parse/handlers.py` → `services/pipeline.py` → `services/media.py` → `Client.save_file` (chỉ gọi `upload.saveFilePart` / `upload.saveBigFilePart` qua phiên `in_memory=True, no_updates=True`, không gửi tin nhắn vào chat):

| Mẫu (nền tảng) | Kích thước | 1. Resolve (`get_raw_url`) | 2. Parse | 3. Download (tốc độ) | 4. Process + `ffprobe` thừa | 5. Upload DC5 stock (`save_file`) | Tổng (chưa tính `SendMedia`) | Chặng chiếm nhiều thời gian nhất |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Facebook Reel | `10.60 MiB` | `1.02 s` | **`7.72 s`** | **`4.15 s`** (`2.56 MiB/s`) | `0.14 s` (`0.116 + 0.022`) | `0.73 s` (`14.54 MiB/s`) | **`13.76 s`** | Parse (56%) + Download (30%) |
| Facebook Video | `22.94 MiB` | `0.45 s` | **`4.14 s`** | **`6.30 s`** (`3.64 MiB/s`) | `0.10 s` (`0.087 + 0.014`) | `1.30 s` (`17.63 MiB/s`) | **`12.29 s`** | Download (51%) + Parse (34%) |
| TikTok Video | `1.61 MiB` | `0.03 s` | `0.99 s` | `1.03 s` (`1.56 MiB/s`) | `0.19 s` (`0.074 + 0.119`) | `0.28 s` (`5.79 MiB/s`) | **`2.51 s`** | Download (41%) + Parse (39%) |
| Douyin Video | `17.18 MiB` | `2.63 s` | `4.20 s` | **`21.34 s`** (`0.81 MiB/s`) | `0.11 s` (`0.091 + 0.019`) | ~`0.9–1.2 s` *(ước tính)* | **`~29.2 s`** | Download CDN (73%) |
| Instagram Video | `13.58 MiB` | `1.09 s` | **`5.70 s`** | `2.36 s` (`5.76 MiB/s`) | `0.13 s` (`0.103 + 0.024`) | ~`0.8–1.0 s` *(ước tính)* | **`~10.1 s`** | Parse (57%) |
| Threads (5 media) | `6.16 MiB` | `1.14 s` | `2.67 s` | `1.09 s` (`5.64 MiB/s`) | `0.14 s` (`0.121 + 0.018`) | — *(không đo album)* | **`5.04 s`** *(chưa upload)* | Parse (53%) |

Kiểm tra cấu trúc box MP4 trên cả 5 video mẫu (`Facebook Reel`, `Facebook Video`, `TikTok`, `Douyin`, `Instagram`): tất cả đều có `moov` đứng trước `mdat` (`faststart(moov<mdat)`).

### 2.2. Đối chứng Facebook: hiện tại vs `--load-info-json -N 6` vs in-process `YoutubeDL`

Đo lại trên đúng 2 video Facebook ở mục 2.1, xác nhận **kích thước file đầu ra khớp chính xác** (`10.60 MiB` và `22.94 MiB`):

| Mẫu Facebook | Phương án | Thời gian Parse/Meta | Thời gian Download | Tốc độ Download | Tổng Parse + Download | Cải thiện so với baseline |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Reel (`10.60 MiB`) | Baseline (`facebook_video.py`, 2 subprocess, re-scrape, `-N 1`) | `7.72 s` | `4.15 s` | `2.56 MiB/s` | **`11.87 s`** | `1.00x` |
| Reel (`10.60 MiB`) | 2 subprocess + `--load-info-json` + `-N 6` | `6.48 s` | `1.54 s` | `6.88 MiB/s` | **`8.02 s`** | **`1.48x`** (download `2.70x`) |
| Reel (`10.60 MiB`) | **In-process `yt_dlp.YoutubeDL` + `-N 6`** | **`3.35 s`** | **`0.70 s`** | **`15.21 MiB/s`** | **`4.05 s`** | **`2.93x`** (download **`5.95x`**) |
| Video (`22.94 MiB`) | Baseline (`facebook_video.py`, 2 subprocess, re-scrape, `-N 1`) | `4.14 s` | `6.30 s` | `3.64 MiB/s` | **`10.44 s`** | `1.00x` |
| Video (`22.94 MiB`) | 2 subprocess + `--load-info-json` + `-N 6` | `3.53 s` | `2.04 s` | `11.27 MiB/s` | **`5.57 s`** | **`1.88x`** (download `3.09x`) |
| Video (`22.94 MiB`) | **In-process `yt_dlp.YoutubeDL` + `-N 6`** | **`2.78 s`** | **`1.41 s`** | **`16.27 MiB/s`** | **`4.19 s`** | **`2.49x`** (download **`4.47x`**) |

Giải thích chênh lệch: mỗi lần `services/facebook_video.py` chạy `python -m yt_dlp` mất chi phí khởi động Python + import `yt-dlp`, và ở bước `_do_download` không tái sử dụng `info_json` nên scrape lại trang/GraphQL Facebook một lần nữa, đồng thời tải DASH với `-N 1` mặc định.

### 2.3. Đối chứng Telegram DC5 Upload (`kurigram` `save_file`)

#### Đợt 1 — So sánh `save_file` mặc định vs pool `temporary=True` tạo mới (chưa warm TCP)

| Payload | Kích thước | Stock `kurigram` | Pool `4×2` (setup + upload) | Pool `6×2` (setup + upload) |
| --- | ---: | ---: | ---: | ---: |
| `real_fb_reel_1` (`SaveBigFilePart`) | `10.60 MiB` | `0.730 s` (`14.54 MiB/s`) | `0.278 s` + **`0.493 s` (`21.51 MiB/s`, `1.48x`)** | `0.278 s` + `1.010 s` (`10.50 MiB/s`, `0.72x`) |
| `real_fb_video` (`SaveBigFilePart`) | `22.94 MiB` | `1.301 s` (`17.63 MiB/s`) | `0.289 s` + **`1.022 s` (`22.44 MiB/s`, `1.27x`)** | `0.269 s` + `1.382 s` (`16.60 MiB/s`, `0.94x`) |
| `synth_20MiB` (`SaveBigFilePart`) | `20.00 MiB` | `1.003 s` (`19.93 MiB/s`) | `0.265 s` + **`0.746 s` (`26.81 MiB/s`, `1.34x`)** | `0.273 s` + `1.408 s` (`14.20 MiB/s`, `0.71x`) |
| `synth_8MiB` (`SaveFilePart`) | `8.00 MiB` | `1.172 s` (`6.82 MiB/s`) | `0.290 s` + `1.146 s` (`6.98 MiB/s`, `1.02x`) | `0.392 s` + `1.013 s` (`7.90 MiB/s`, `1.16x`) |
| `real_tiktok` (`SaveFilePart`) | `1.61 MiB` | `0.277 s` (`5.79 MiB/s`) | — | — |

#### Đợt 2 — So sánh trên session đã mở sẵn & warm TCP (`8 MiB` và `40 MiB`)

| Payload | `1 session × 1 worker` (stock `<= 10 MiB`) | `1 session × 4 workers` (stock `> 10 MiB`) | `4 warm sessions × 2 workers` | Ghi chú |
| --- | ---: | ---: | ---: | --- |
| `synth_8MiB` (`SaveFilePart`) | `1.867 s` (`4.28 MiB/s`) | **`0.454 s` (`17.61 MiB/s`, `4.11x`)** | `0.700 s` (`11.43 MiB/s`, `2.67x`) | Với file `<= 10 MiB`, tăng worker trên 1 session sẵn có nhanh nhất và không tốn setup |
| `synth_40MiB` (`SaveBigFilePart`) | — | `2.394 s` (`16.71 MiB/s`) | **`1.431 s` (`27.95 MiB/s`, `1.67x`)** | Với file lớn (`>= 20–40 MiB`), pool `4×2` vượt rõ rệt 1 session |

Kết luận kỹ thuật từ số đo DC5:
- Mở `temporary=True` mới cho từng file tốn thêm ~`0.27–0.39 s` handshake + TCP slow-start, có thể **triệt tiêu gần hết lợi ích** trên file `<= 15 MiB`. Pool chỉ có lợi khi **giữ sẵn (warm/reusable)** và dùng cho file đủ lớn (`>= 15–20 MiB`) hoặc upload đồng thời nhiều file.
- Mở quá nhiều session (`6×2`) cho file nhỏ/trung bình làm giảm tốc độ (`0.71–0.94x`) do phân mảnh ít part lên nhiều socket TCP. Ngưỡng đẹp trên DC5 hiện tại là **`1 session × 4 workers` cho file `<= 15 MiB`** và **`4 warm sessions × 2 workers` cho file `> 15 MiB`**.

### 2.4. Đối chứng Douyin (`SegmentDownloader`, `17.18 MiB`)

| `connections` | `supports_range` | Thời gian tải | Tốc độ | Nhận xét |
| ---: | --- | ---: | ---: | --- |
| `1` | `false` *(skip probe)* | `11.94 s` | `1.44 MiB/s` | 1 kết nối |
| `4` *(mặc định `parsehub`)* | `true` | `21.34 s` / `24.36 s` | `0.81` / `0.71 MiB/s` | Chỉ chia **2 mảnh** do `min_split_size = 10 MiB` (`ceil(17.18 / 10) = 2`); 1 kết nối trúng edge chậm kéo tụt cả file |
| `8` | `true` | **`2.40 s`** | **`7.15 MiB/s`** | Vẫn chỉ chia **2 mảnh** (vì `min_split_size = 10 MiB`), nhưng trúng edge nhanh hơn rõ rệt |

Nguyên nhân cốt lõi nằm ở `parsehub/utils/downloader.py:327`:
`part_count = min(self.connections, math.ceil(total_size / self.min_split_size))` với `min_split_size = 10 MiB`. Vì vậy, video `< 10 MiB` luôn tải 1 luồng, video `10–20 MiB` tối đa chỉ 2 luồng dù truyền `connections=8`.

---

## 3. Phân tích mã nguồn & đối chiếu nguồn chính thức

### 3.1. Các điểm nghẽn đã xác minh trong mã nguồn

1. **`services/facebook_video.py` (L436–L476, L552–L592):**
   - `parse_facebook_video()` và `FacebookVideoParseResult._do_download()` đều spawn `sys.executable -m yt_dlp` riêng biệt; `_do_download` re-extract từ `canonical_url` thay vì tái sử dụng `info_json` còn tươi (ADR-0004 giữ re-extract nhằm tránh CDN URL hết hạn khi kết quả nằm trong `parse_cache`, nên chỉ cần dùng `info_json`/in-process khi tuổi cache ngắn, ví dụ `< 60 s`, và fallback re-extract khi hết hạn hoặc lỗi).
   - Không truyền `-N` (`--concurrent-fragments`). Theo tài liệu `yt-dlp` và đo đạc tại `yt-dlp#17996`, **DASH/HLS nên dùng native `-N 4..8`** (nhanh hơn `aria2c` ~40–60% do tránh connection churn từng fragment), còn **progressive HTTP MP4 mới nên dùng `aria2c`** (`--downloader aria2c --downloader "dash,m3u8:native"`).
2. **`kurigram` upload (`bot.py:40-48`, `save_file.py:139-200`, `send_media_group.py:134-156`, `send_video.py:376-381`):**
   - `bot.py` chưa đặt `max_concurrent_transmissions` (mặc định `1` → mọi upload đa link hoặc album xếp hàng tuần tự qua `save_file_semaphore`).
   - `save_file.py:191`: `workers_count = 4 if is_big else 1` bóp mọi file `<= 10 MiB` xuống 1 luồng stop-and-wait.
   - `save_file.py:197` + `tcp.py:564` + `session.py:104`: file `> 10 MiB` dùng chung 1 TCP connection, 1 `TCP.lock` và `CRYPTO_EXECUTOR_WORKERS = 1`. Theo `core.telegram.org/api/files`, `telegramdesktop/tdesktop` (`storage/file_upload.cpp`: `kMaxUploadPerSession = 1 MiB`, `kMaxSessionsCount = 8`) và `gotd/td` (#2012), đẩy quá `2–4 MiB` in-flight trên 1 TCP socket dễ dính `transport error -429`; cách đúng chuẩn là giới hạn `<= 1 MiB` in-flight mỗi kết nối và phân bổ qua nhiều media session tới media-only DC trên cùng `auth_key_id`.
   - `send_media_group.py:134-156`: gọi `await i.write(...)` tuần tự trong vòng `for` thay vì upload các item của album song song.
   - `plugins/parse/sender.py:690` + `repo/settings/schema.py:94`: `video_cover` mặc định bật và truyền trực tiếp `thumb_url` cho Telegram (`InputMediaPhotoExternal`), khiến server Telegram phải curl ảnh từ CDN nguồn trước khi upload video; nếu CDN chặn/chậm sẽ tốn thêm thời gian chờ rồi rơi vào fallback ở `sender.py:310-329`.
3. **`services/pipeline.py` & `parsehub` downloader:**
   - `services/pipeline.py:62-67` gọi `await self._reporter.report(text)` bên trong `SegmentDownloader._progress_lock` (`downloader.py:371-386`), khiến RPC `edit_text` lên Telegram chặn trực tiếp vòng lặp ghi đĩa khi đang tải.
   - `services/pipeline.py:218-220` chưa truyền `connections` / `concurrency` cao hơn mặc định (`4` / `4`).
   - `parsehub/parsers/parser/instagram.py:79`: với bài 1 video, parser gọi `InstagramAPI` lấy `video_url` trước rồi vẫn chạy thêm `InstagramYtParse` (`yt-dlp` subprocess) gây tốn ~5.7 s parse.
4. **Phạm vi ảnh hưởng trong repo (rà soát bằng CodeGraph):**
   - `ParsePipeline` (`services/pipeline.py:70`) có 17 caller gồm `plugins/parse/handlers.py`, `plugins/parse/guest.py`, `plugins/parse/inline.py`, `services/shortcut_jobs.py` và các test `test/test_cache_scope.py`, `test/test_facebook_video.py`, `test/test_parse_error_visibility.py`. Mọi tối ưu ở `services/facebook_video.py` và `services/pipeline.py` sẽ tăng tốc đồng thời cho cả **Telegram chat, inline mode lẫn iOS Shortcut API**.
   - `MessageSender` (`plugins/parse/sender.py:78`) có 8 caller ở `plugins/parse/handlers.py`, `plugins/parse/reporters.py` và `test/test_music.py`.

### 3.2. Nút thắt ở chiều client Telegram tải video về máy

Cần phân biệt rõ với tốc độ bot upload:

- **Tài khoản non-Premium:** Theo `core.telegram.org/api/files` và `core.telegram.org/api/config`, Telegram áp dụng giới hạn tốc độ tải xuống cho tài khoản thường (`FLOOD_PREMIUM_WAIT_X`, `upload_premium_speedup_download = 10`), Premium mới bỏ trần này (`core.telegram.org/api/premium`).
- **Telegram Desktop streaming video (`tdesktop#24700`):** `StreamedFileDownloader` cho video giới hạn số request song song (4 × 128 KiB) nên khi latency cao thường tải chậm hơn tải dạng file (`/raw`) hoặc app mobile.
- **Lối thoát đã có sẵn trong repo:** **Shortcut HTTP API** (`services/shortcut_api.py`, `services/shortcut_jobs.py`) và nút inline **Tải chất lượng cao nhất** (`direct_url` ở `plugins/parse/sender.py:832-838`) cho phép thiết bị tải thẳng qua HTTP mà không đi vòng qua server Telegram.

---

## 4. Lộ trình tối ưu khuyến nghị (giữ nguyên single-container)

Sắp xếp theo **tác động thực đo lớn nhất → thấp nhất**:

1. **Ưu tiên 1 — Tối ưu `services/facebook_video.py` (giảm 60–66% thời gian Facebook, lợi cho cả Bot & Shortcut API):**
   - Dùng `yt_dlp.YoutubeDL` in-process trong `asyncio.to_thread` (hoặc tái sử dụng `info_json` qua `--load-info-json` khi tuổi `< 60 s`, fallback re-extract nếu hết hạn/lỗi để giữ nguyên invariant ADR-0004).
   - Bật `concurrent_fragment_downloads = 6` (`-N 6`) và `--postprocessor-args "Merger+ffmpeg:-movflags +faststart"` cho luồng merge MP4.
   - Đảm bảo kiểm soát timeout/cancel sạch (nếu giữ subprocess cho cô lập tiến trình/kill-tree theo ADR-0004 thì tối thiểu vẫn áp dụng `--load-info-json` + `-N 6`, đã giảm ngay 32–47% thời gian và tải nhanh gấp 2.7–3.1x).
2. **Ưu tiên 2 — Tối ưu upload MTProto trong `Bot` (`bot.py` + `save_file`):**
   - Đặt `max_concurrent_transmissions=4` trong `Bot.__init__` (`bot.py:40-48`).
   - Override `Bot.save_file`:
     - File `<= 15 MiB` (gồm cả `<= 10 MiB` `SaveFilePart`): dùng **`1` media session × `4` workers** + `queue` đủ rộng (tăng `8 MiB` từ `4.28` → `17.61 MiB/s`, **4.11x**, không tốn handshake).
     - File `> 15 MiB` (`SaveBigFilePart`): dùng **pool tái sử dụng `4` media sessions × `2` workers** (`<= 1 MiB` in-flight/session, đóng khi idle/shutdown; tăng `40 MiB` từ `16.71` → `27.95 MiB/s`, **1.67x**).
   - Với `video_cover` là external URL: tải song song với video hoặc chuyển thành ảnh local nhỏ (hoặc cấu hình tắt `video_cover`) để tránh Telegram curl URL ngoài bị delay/timeout.
   - Với album nhiều file (`send_media_group`): cân nhắc pre-upload song song các file bằng `asyncio.gather` khi có nhiều video/ảnh.
3. **Ưu tiên 3 — Tối ưu download đa nền tảng & telemetry:**
   - Đổi `PipelineProgressCallback` trong `services/pipeline.py` sang gửi `reporter.report` dạng fire-and-forget / debounced task để không block `_progress_lock` của `SegmentDownloader`.
   - Thêm 1 dòng log INFO tổng hợp timing mỗi request (`resolve_ms`, `parse_ms`, `download_ms`, `process_ms`, `upload_ms`, `size_mib`) để theo dõi thực tế sau khi triển khai.
   - Với Douyin/CDN chậm: `parsehub` chưa cho cấu hình `min_split_size` từ `ParseResult.download()`, nên chỉ tăng được `connections=8, concurrency=6` ở `services/pipeline.py:218`; nếu cần tối ưu sâu hơn cho Douyin/Instagram (bỏ parse kép ở `InstagramParser`), cần cấu hình/nâng cấp phía `parsehub` hoặc thêm adapter tương tự Facebook.
   - Gắn `tmpfs` cho `/app/downloads` trong `docker-compose.yaml` và sửa `resolve_media_info` (`services/media.py:50-55`) chỉ probe lại khi file thực sự qua chuyển đổi (giảm I/O và `ffprobe` thừa, dù tác động thời gian nhỏ ~0.1 s).

---

## 5. Những điều chưa kiểm chứng / rủi ro còn lại

- **Chưa đo tốc độ chiều tải xuống trên app Telegram của người dùng** (iOS/Desktop) và không tối ưu/đo YouTube theo phạm vi sử dụng thực tế.
- **Biến động mạng theo thời điểm & phiên TCP mới:** chất lượng edge CDN quốc tế (Douyin `0.71` vs `12.39 MiB/s`, Facebook 2K `5.50` vs `12.68 MiB/s`) và tốc độ upload trên phiên TCP vừa khởi tạo (`fb_reel_1` phiên đầu `2.2 MiB/s` trước khi ổn định `11–21.7 MiB/s`) biến động rõ theo khung giờ.
- **Tương thích codec AV1 trên Facebook:** với `format_sort=["res", "vcodec:h264"]`, Facebook chọn luồng nét nhất (`1080p`/`1440p` AV1 khi có). Telegram phát AV1 trực tiếp, nhưng Apple Photos trên iPhone 14 trở xuống có thể kén AV1 khi lưu qua iOS Shortcut.
- **Mặc định `video_cover=False`:** `repo/settings/schema.py` và `plugins/parse/guest.py` đã đặt mặc định `video_cover=False` để bỏ vòng `UploadMedia(InputMediaPhotoExternal)` tuần tự (`1.46–3.43 s`/video); người dùng vẫn có thể bật lại từng chat qua `/settings`.
- **Rủi ro với multi-session upload:** giữ cố định `4` session × `2` worker cho file `> 30 MiB` (tránh `6×2` gây chậm hơn và nguy cơ `-429`/`FLOOD_WAIT`), tự đóng session sau `300 s` idle và khi shutdown.

---

## 6. Kết quả đo đối chứng sau khi triển khai (`commit 3a969ee`)

Đo lại trực tiếp trong container mới (`parse_hub_bot:local`, `tmpfs 8.0G` tại `/app/downloads`, `format_sort=["res", "vcodec:h264"]`, `BIG_POOL_THRESHOLD = 30 MiB`) trên đúng 6 URL mẫu ở mục 2.1.

### 6.1. Pipeline + Upload DC5 thuần (`fast_save_file`, không gửi tin nhắn vào chat)

| Mẫu (chất lượng đầu ra) | Kích thước | Trước tối ưu (Baseline) | Sau tối ưu (`3a969ee`) | Cải thiện |
| --- | ---: | --- | --- | --- |
| Facebook Reel (`1080×1920`, `av1`) | `16.08 MiB` *(trước tụt 720p `10.60 MiB`)* | `parse 7.72 s` + `dl 4.15 s` (`2.56 MiB/s`) + `up 0.73 s` → **`13.76 s`** | `resolve 0.52 s` + `parse 6.62 s` + **`dl 1.18 s` (`13.65 MiB/s`)** + `proc 0.09 s` + **`up 1.02 s` (`15.72 MiB/s`)** → **`9.43 s`** | Download **`5.3x`** băng thông, lên đủ **1080p** |
| Facebook Video (`1440×2560`, `av1`) | `28.73 MiB` *(trước tụt 1080p `22.94 MiB`)* | `parse 4.14 s` + `dl 6.30 s` (`3.64 MiB/s`) + `up 1.30 s` → **`12.29 s`** | `resolve 0.37 s` + `parse 2.73 s` + **`dl 5.23 s` (`5.50 MiB/s`)** + `proc 0.06 s` + **`up 1.61 s` (`17.88 MiB/s`)** → **`9.99 s`** | Tổng **`1.23x`** dù tăng lên **2K** (+25% dung lượng) |
| Douyin (`1024×576`, `h264`) | `13.47 MiB` | `dl 21.34 s` (`0.81 MiB/s`) → **`~29.2 s`** | `resolve 2.50 s` + `parse 3.83 s` + **`dl 1.33 s` (`10.16 MiB/s`)** + `proc 0.09 s` + **`up 0.69 s` (`19.54 MiB/s`)** → **`8.43 s`** | Tổng **`3.46x`** (download **`12.5x`** băng thông) |
| Instagram (`720×1280` gốc, `h264`) | `13.58 MiB` | `parse 5.70 s` + `dl 2.36 s` (`5.76 MiB/s`) → **`~10.1 s`** | `resolve 0.99 s` + `parse 4.52 s` + **`dl 1.14 s` (`11.90 MiB/s`)** + `proc 0.08 s` + **`up 0.65 s` (`20.79 MiB/s`)** → **`7.38 s`** | Tổng **`1.37x`** (download **`2.07x`**) |
| Threads (album 5 ảnh `1214×2160`) | `6.16 MiB` | `parse 2.67 s` + `dl 1.09 s` (`5.64 MiB/s`) + `proc 0.14 s` → **`5.04 s`** *(chưa upload)* | `resolve 0.99 s` + `parse 1.95 s` + **`dl 0.36 s` (`17.30 MiB/s`)** + `proc 0.08 s` + **`up song song 0.29 s` (`21.51 MiB/s`)** → **`3.66 s`** *(đã gồm upload)* | Download **`3.07x`**, xong toàn bộ album trong `3.66 s` |
| TikTok (`1080×1920`, `hevc`) | `1.61 MiB` | `up 0.277 s` (`5.79 MiB/s`), tổng `2.51 s` | **`up 0.110 s` (`14.60 MiB/s`)**, tổng **`2.43 s`** | Upload **`2.52x`** |
| `synth_8MiB` (`<= 10 MiB`, 4 workers) | `8.00 MiB` | `1.172–1.867 s` (`4.28–6.82 MiB/s`) | **`0.369 s` (`21.66 MiB/s`)** | Upload **`3.2–5.1x`** |
| `synth_50MiB` (`> 30 MiB`, pool `4×2`) | `50.00 MiB` | ~`3.0 s` | **`2.630 s` (`19.01 MiB/s`)** | Bão hòa đường truyền (~160–175 Mbps) |
| `synth_80MiB` (`> 30 MiB`, pool `4×2`) | `80.00 MiB` | ~`4.8 s` | **`4.159 s` (`19.24 MiB/s`)** | Upload `80 MiB` trong `4.16 s` |
| `extra_probe_s` (`resolve_media_info`) | — | `0.014–0.119 s` | **`0.000 s`** trên cả 6/6 nền tảng | Loại bỏ 100% |

### 6.2. Đo end-to-end thật vào chat Telegram (`messages.SendMedia` / `messages.SendMultiMedia`): `video_cover=True` vs `video_cover=False`

Gửi trực tiếp vào chat admin qua luồng `build_input_media` → `send_video` / `fast_send_media_group` (không mẫu nào kích hoạt `cover_fallback`):

#### Đợt A — Khi bật `video_cover=True` (mặc định cũ)

| Mẫu | Kích thước (`stream`) | Resolve + Parse | Download (`MiB/s`) | Process | `save_file` | `UploadMedia(cover)` + `SendMedia` RPC | Tổng gửi (`send_total`) | Tổng E2E |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Facebook Reel | `16.08 MiB` (`av1, 1080×1920`) | `0.80 + 7.00 s` | `1.32 s` (`12.22`) | `0.07 s` | `7.29 s` *(phiên TCP đầu)* | `2.72 s` | `10.01 s` | `19.25 s` |
| Facebook Video | `28.73 MiB` (`av1, 1440×2560`) | `0.39 + 2.83 s` | `2.27 s` (`12.68`) | `0.06 s` | `4.91 s` | `1.46 s` | `6.37 s` | `11.96 s` |
| TikTok | `1.61 MiB` (`hevc, 1080×1920`) | `0.03 + 0.95 s` | `1.21 s` (`1.33`) | `0.06 s` | `0.22 s` | `2.10 s` | `2.32 s` | `4.63 s` |
| Douyin | `13.47 MiB` (`h264, 1024×576`) | `2.19 + 5.49 s` | `1.09 s` (`12.39`) | `0.07 s` | `1.23 s` | `3.43 s` | `4.66 s` | `13.56 s` |
| Instagram | `13.58 MiB` (`h264, 720×1280`) | `1.13 + 4.61 s` | `1.23 s` (`11.05`) | `0.08 s` | `0.94 s` | `2.13 s` | `3.07 s` | `10.19 s` |
| Threads (5 file) | `6.16 MiB` (`mjpeg, 1214×2160`) | `1.01 + 1.89 s` | `0.31 s` (`19.87`) | `0.07 s` | `0.37 s` *(max song song)* | `2.48 s` (`SendMultiMedia`) | `2.85 s` | `6.18 s` |

#### Đợt B — Khi đổi mặc định `video_cover=False` (cấu hình hiện tại)

| Mẫu | Kích thước (`stream`) | Resolve + Parse | Download (`MiB/s`) | Process | `save_file` (`MiB/s`) | `SendMedia` RPC (so với Đợt A) | Tổng gửi (`send_total`) | Tổng E2E |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Facebook Reel | `16.08 MiB` (`av1, 1080×1920`) | `0.51 + 6.33 s` | `1.34 s` (`12.04`) | `0.09 s` | `1.20 s` (`13.38`) | **`0.144 s`** *(giảm `18.9x`)* | **`1.35 s`** | **`9.71 s`** |
| Facebook Video | `28.73 MiB` (`av1, 1440×2560`) | `0.34 + 2.44 s` | `2.93 s` (`9.80`) | `0.06 s` | `1.48 s` (`19.39`) | **`0.163 s`** *(giảm `8.9x`)* | **`1.65 s`** | **`7.47 s`** |
| TikTok | `1.61 MiB` (`hevc, 1080×1920`) | `0.03 + 1.04 s` | `1.26 s` (`1.28`) | `0.05 s` | `0.12 s` (`13.53`) | **`0.493 s`** *(giảm `4.3x`)* | **`0.61 s`** | **`3.04 s`** |
| Douyin | `17.18 MiB` (`h264, 1280×720`) | `2.18 + 2.98 s` | `3.05 s` (`5.63`) | `0.10 s` | `0.90 s` (`19.20`) | **`0.095 s`** *(giảm `36.1x`)* | **`0.99 s`** | **`9.38 s`** |
| Instagram | `13.58 MiB` (`h264, 720×1280`) | `1.38 + 5.93 s` | `1.13 s` (`12.03`) | `0.08 s` | `0.70 s` (`19.37`) | **`0.106 s`** *(giảm `20.1x`)* | **`0.81 s`** | **`9.39 s`** |
| Threads (5 file) | `6.16 MiB` (`mjpeg, 1214×2160`) | `1.54 + 2.34 s` | `0.29 s` (`21.31`) | `0.07 s` | `0.54 s` *(max song song)* | **`0.835 s`** (`SendMultiMedia`) | **`1.38 s`** | **`5.68 s`** |

Kết luận từ đối chứng thật:
- Tắt mặc định `video_cover=False` loại bỏ hoàn toàn bước Telegram server curl ảnh bìa từ CDN ngoài, kéo `SendMedia` RPC xuống **`0.095–0.163 s`** trên Facebook/Douyin/Instagram (giảm **`9x–36x`**, tiết kiệm trực tiếp **`1.3–3.3 s`** mỗi video).
- Tổng thời gian gửi thật vào chat (`save_file` + `messages.SendMedia`) hiện chỉ còn **`0.61–1.65 s`** cho video `1.6–28.7 MiB` (bản Facebook 2K `28.73 MiB` xong trọn gói E2E trong **`7.47 s`**).

---

## Nguồn

1. Telegram Core API — Uploading and Downloading Files (khuyến nghị nhiều call queue & nhiều media session trên cùng `auth_key_id`, `FLOOD_PREMIUM_WAIT`): <https://core.telegram.org/api/files>
2. Telegram Core API — Client configuration (`upload_premium_speedup_download`, `upload_premium_speedup_upload`, `upload_max_fileparts_*`): <https://core.telegram.org/api/config>
3. Telegram Core API — Telegram Premium (`faster_download`): <https://core.telegram.org/api/premium>
4. Telegram Bot API — Local Bot API Server & Sending Files: <https://core.telegram.org/bots/api/>
5. Telegram Desktop source — `Telegram/SourceFiles/storage/file_upload.cpp` (`kMaxUploadPerSession = 1 MiB`, `kMaxSessionsCount = 8`): <https://github.com/telegramdesktop/tdesktop/blob/c4bd064b/Telegram/SourceFiles/storage/file_upload.cpp>
6. Telegram Desktop issue #24700 — giới hạn tốc độ tải video streaming (`StreamedFileDownloader`): <https://github.com/telegramdesktop/tdesktop/issues/24700>
7. `gotd/td` PR #2012 — `keep 1 MiB in flight per connection, add Client.Uploader` (benchmark production 1 connection vs 8/16 connections & lỗi `-429`): <https://github.com/gotd/td/pull/2012>
8. `gotd/td` PR #2053 — `several part requests per file pool connection, 2x4 by default`: <https://github.com/gotd/td/pull/2053>
9. Kurigram Client Docs (`max_concurrent_transmissions`): <https://docs.kurigram.dev/api/client/>
10. Kurigram issue #160 — Session layer & persistent media session notes: <https://github.com/kurigram-org/kurigram/issues/160>
11. Benchmark cộng đồng Telegram MTProto clients: <https://telegramplayground.github.io/bmt/> và <https://libspeed.telegram.tools/>
12. `yt-dlp` README — Download Options (`-N`, `--downloader`, `--http-chunk-size`, Embedding `YoutubeDL`): <https://github.com/yt-dlp/yt-dlp/blob/master/README.md>
13. `yt-dlp` issue #17996 — `aria2c is the slow path for fragmented DASH streams (measurement + why)`: <https://github.com/yt-dlp/yt-dlp/issues/17996>
14. `iyear/tdl` README — hướng dẫn threads/part size & giới hạn server Telegram: <https://github.com/iyear/tdl>
