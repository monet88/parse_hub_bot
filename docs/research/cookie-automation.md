# Tự động hóa cookie cho parse-hub-bot khi chạy trên PC / Docker tại máy nhà

Ngày khảo sát: 2026-12-20. Phạm vi: bot chạy trên chính máy của owner (Windows PC hoặc Docker Desktop trên cùng máy), các nền tảng Facebook, Instagram, Threads, TikTok, Douyin, Xiaohongshu. Báo cáo dựa trên tài liệu chính thức, README/source và issue tracker của công cụ; những chỗ là suy luận cho repo này được ghi rõ.

## Kết luận ngắn

1. **Không có cơ chế refresh token cho cookie phiên của các nền tảng này.** Cookie trình duyệt là bearer credential hết hạn/được xoay vòng ở phía server; "tự động" thực tế là **tự động sao chép cookie mới từ trình duyệt đang đăng nhập sang bot**, không phải tự gia hạn phiên. Khi trình duyệt mất đăng nhập thì vẫn cần người dùng đăng nhập lại.
2. **Khuyến nghị: Chrome MV3 extension + endpoint sync nội bộ không cần token, chỉ expose trên loopback của host (`127.0.0.1:8787`), dùng chung cho cả bot chạy native trên PC lẫn bot trong Docker trên cùng máy.** Extension đọc cookie qua `chrome.cookies` (trình duyệt tự giải mã cookie `HttpOnly`, kể cả cookie được mã hóa App-Bound Encryption trên Windows), đẩy sang bot khi cookie đổi hoặc theo lịch; bot validate rồi mới thay cookie trong `data/config/platform_config.yaml`.
3. **Không nên dựa vào `yt-dlp --cookies-from-browser` cho Chrome/Chromium trên Windows hoặc trong Docker.** Chrome 127+ dùng App-Bound Encryption khiến công cụ bên thứ ba không giải mã được cookie v20, và Chrome đang mở còn khóa SQLite cookie DB; maintainer yt-dlp nói không có kế hoạch sửa cho Windows Chrome. Container Linux cũng không truy cập được DPAPI/COM/Keychain của trình duyệt host.
4. **CookieCloud** là lựa chọn mã nguồn mở đã có sẵn cho đồng bộ cookie tự host, có mã hóa đầu-cuối và extension đang được duy trì; nhưng nó cần thêm một server và vẫn phải viết đoạn glue để chuyển dữ liệu cookie sang định dạng `platform_config.yaml` của bot. Với các nền tảng cố định, extension nhỏ + endpoint trong bot gọn hơn và kiểm soát được validate/redaction.
5. **Playwright persistent context / `storageState`** phù hợp khi muốn bot tự sở hữu một browser profile riêng để đăng nhập và xuất state định kỳ; nó không tự đọc phiên Chrome chính của người dùng, nặng runtime hơn và vẫn cần đăng nhập/2FA thủ công khi phiên hết hạn. Không phải lựa chọn chính cho kịch bản "đã login sẵn trong Chrome".

## 1. Hiện trường các cách đang được dùng

### 1.1. `--cookies-from-browser` của yt-dlp / gallery-dl

yt-dlp hỗ trợ đọc cookie trực tiếp từ profile trình duyệt:

```text
--cookies-from-browser BROWSER[+KEYRING][:PROFILE][::CONTAINER]
```

README hiện tại liệt kê các browser hỗ trợ: `brave, chrome, chromium, edge, firefox, opera, safari, vivaldi, whale`; trên Linux hỗ trợ keyring `basictext, gnomekeyring, kwallet, kwallet5, kwallet6`; mặc định dùng profile được truy cập gần nhất. Cờ `--cookies FILE` thì đọc **và ghi lại** cookie jar vào file Netscape, nên không nên trỏ thẳng vào file master đang dùng chung. [Nguồn: yt-dlp README](https://github.com/yt-dlp/yt-dlp/blob/master/README.md)

Hạn chế thực tế trên Windows:

- Từ Chrome 127 (7/2024), Google chuyển cookie/password trên Windows sang **App-Bound Encryption**: dữ liệu được mã hóa gắn với bản thân ứng dụng Chrome (qua COM elevation service), thay vì DPAPI chỉ gắn với user đăng nhập. Công cụ bên thứ ba chạy cùng user không còn đọc/giải mã được cookie như trước. [Nguồn: Google Online Security Blog, 2024-07-30](https://security.googleblog.com/2024/07/improving-security-of-chrome-cookies-on.html)
- Issue yt-dlp #15401 (mở 2025-12-25, đóng 2026-01-03) hỏi về việc hỗ trợ giải mã cookie Chrome v20 trên Windows; maintainer trả lời **không có kế hoạch** và chỉ ra người dùng Chromium+Windows còn gặp lỗi khóa SQLite trước cả vấn đề giải mã. [Nguồn: yt-dlp issue #15401](https://github.com/yt-dlp/yt-dlp/issues/15401)
- Issue #7271 (mở 2023, vẫn mở, cập nhật 2025-12-29): `--cookies-from-browser` báo `Permission denied` khi Chrome/Chromium đang mở trên Windows; phải đóng trình duyệt mới đọc được DB. [Nguồn: yt-dlp issue #7271](https://github.com/yt-dlp/yt-dlp/issues/7271)

Với Docker Desktop trên Windows, container Linux không có DPAPI/COM của Windows và không tiến trình nào đọc được key App-Bound của Chrome host; mount thư mục profile vào container cũng không giải quyết được mã hóa (suy luận trực tiếp từ cơ chế App-Bound Encryption và keyring Linux mà yt-dlp yêu cầu). Vì vậy cách này chỉ còn khả dụng tương đối trên một số tổ hợp Linux/macOS hoặc Firefox, không phải lựa chọn ổn định cho Chrome trên máy Windows của owner.

### 1.2. Chrome MV3 extension + endpoint sync nội bộ (khuyến nghị)

Chrome cung cấp API `chrome.cookies` cho extension: cần permission `"cookies"` và host permissions cho các domain muốn đọc; API cho phép query/modify cookie, nhận sự kiện thay đổi (`chrome.cookies.onChanged`), và trả về đầy đủ thuộc tính kể cả cookie `HttpOnly` (ví dụ `xs` của Facebook, `sessionid` của Threads). [Nguồn: Chrome Extensions — chrome.cookies API](https://developer.chrome.com/docs/extensions/reference/api/cookies)

Service worker của MV3 là event-driven, không chạy nền vĩnh viễn: Chrome có thể terminate sau 30 giây không hoạt động (hoặc request quá 5 phút), và đánh thức lại khi có event. Vì vậy không giữ state quan trọng trong biến RAM của worker; dùng `chrome.storage.local` và thiết kế idempotent. [Nguồn: Chrome for Developers — extension service worker lifecycle](https://developer.chrome.com/docs/extensions/develop/concepts/service-workers/lifecycle)

`chrome.alarms` từ Chrome 120 cho phép chu kỳ tối thiểu 30 giây (trước đó là 60 giây). [Nguồn: Chrome Extensions — What's new](https://developer.chrome.com/docs/extensions/whats-new) Thực tế nên đặt alarm 5 phút, kết hợp `chrome.cookies.onChanged` có debounce để bắt các lần site xoay cookie; alarm là lưới an toàn khi service worker bị kill hoặc bỏ lỡ event.

Cách hoạt động:

1. Extension cài trong đúng Chrome profile đang đăng nhập tài khoản; manifest xin `cookies`, `alarms`, `storage` và `host_permissions` chỉ cho đúng các domain cần thiết (`https://*.facebook.com/*`, `https://*.threads.com/*`, `http://127.0.0.1/*`).
2. Khi có cookie đổi hoặc tới kỳ alarm, extension gọi `chrome.cookies.getAll({domain})`, lọc `storeId === "0"`, `path === "/"`, root/`www.`, chưa hết hạn và loại bỏ cookie UI biến động (`wd`, `presence`, `dpr`), ghép thành chuỗi header `name=value; ...` đã sắp xếp, gửi tới bot qua HTTP loopback tới URL cố định `http://127.0.0.1:8787/cookie-sync`, không kèm `Authorization`/token.
3. Bot kiểm tra `Host`/`Origin`, platform id, kích thước, cấu trúc cookie và cookie phiên bắt buộc; validate cookie bằng `ParseService.test_cookie(..., record_health=False)` (metadata-only, không làm bẩn `CookieHealth`) rồi mới thay cookie trong `data/config/platform_config.yaml` qua `platform_config_service.edit(...)` và gọi `cookie_health.record_success(..., platform_id=...)`.

Đây là mô hình tương tự các dự án "cookie sync" hiện có, nhưng thu gọn cho đúng các nền tảng cần cookie và không cần thêm service ngoài.

### 1.3. CookieCloud (giải pháp có sẵn)

CookieCloud là công cụ mã nguồn mở đồng bộ cookie và localStorage giữa trình duyệt và server tự host; README nêu hỗ trợ mã hóa đầu-cuối, có thể đặt khoảng thời gian đồng bộ, gồm cả source extension và server; từ 0.3.0 viết lại bằng WXT. [Nguồn: easychen/CookieCloud](https://github.com/easychen/CookieCloud) Bản extension trên Chrome Web Store ghi phiên bản 1.0.4 cập nhật 2026-10-31, release `release-v1.0.4` trên GitHub. [Nguồn: CookieCloud releases](https://github.com/easychen/CookieCloud/releases)

Đánh đổi: CookieCloud cho dữ liệu cookie dạng JSON/đã mã hóa theo định dạng riêng, cần dựng thêm server (hoặc dùng server công khai, không khuyến nghị vì cookie là credential), cần viết bộ chuyển đổi sang định dạng cookie string mà ParseHub/bot đang dùng, và đồng bộ nhiều domain hơn mức bot cần. Nếu muốn "có sẵn, không tự viết extension" thì đây là lựa chọn đáng cân nhắc; nếu muốn kiểm soát validate/redaction và chỉ đồng bộ đúng các domain cần thiết thì extension riêng nhỏ hơn.

### 1.4. Playwright persistent context / `storageState`

Playwright có thể lưu trạng thái xác thực (cookie + localStorage) bằng `browserContext.storageState()` ra file JSON và nạp lại bằng tùy chọn `storageState`; tài liệu chính thức cảnh báo file state chứa cookie/header nhạy cảm có thể dùng để mạo danh tài khoản nên phải nằm ngoài git. [Nguồn: Playwright — Authentication](https://playwright.dev/docs/auth) `launchPersistentContext` cho phép dùng một thư mục profile riêng để giữ phiên giữa các lần chạy. [Nguồn: Playwright API — browserType.launchPersistentContext](https://playwright.dev/docs/api/class-browsertype#browser-type-launch-persistent-context)

Phù hợp khi bot tự mở Chromium profile riêng, tự đăng nhập (người dùng nhập mật khẩu/2FA một lần), rồi định kỳ export storageState hoặc đọc cookie context. Nhược điểm: thêm dependency Playwright + Chromium vào runtime (trái định hướng single-container hiện tại), không dùng chung phiên Chrome chính của owner, phiên hết hạn vẫn phải đăng nhập lại, và trong Docker phải chạy browser trong container với profile volume riêng. Không nên chọn làm cơ chế chính cho kịch bản "Chrome đã login sẵn".

### 1.5. Xuất thủ công bằng extension (Cookie-Editor / Get cookies.txt)

Vẫn phổ biến nhưng không tự động: export file/chuỗi cookie rồi dán vào `/admin` hoặc thay file cấu hình. Phù hợp làm fallback khi extension sync lỗi, không giải quyết yêu cầu tự động.

## 2. PC native hay Docker trên cùng máy?

| Tiêu chí | Bot chạy native trên PC (Windows) | Bot chạy Docker trên cùng PC (Windows Docker Desktop) |
| --- | --- | --- |
| Đọc trực tiếp cookie Chrome host | Bị chặn bởi App-Bound Encryption (Chrome 127+) và khóa SQLite khi Chrome đang mở [5][6][7] | Không thể: container Linux không có DPAPI/COM/keyring của Windows; mount profile vẫn không giải mã được (suy luận từ cơ chế ABE) |
| `yt-dlp --cookies-from-browser` với Chrome/Chromium | Không ổn định/không có kế hoạch hỗ trợ | Không dùng được với Chrome host |
| Extension Chrome + endpoint loopback | Được; bot bind `127.0.0.1:8787`, extension gọi `http://127.0.0.1:8787/cookie-sync` | Được; container chạy cờ `--cookie-sync-bind-all` để bind `0.0.0.0` và compose publish cố định `127.0.0.1:8787:8787` để chỉ loopback host gọi vào container; container ghi cấu hình trong volume `data` |
| Playwright profile riêng | Được nếu chấp nhận thêm browser/Chromium và đăng nhập riêng | Được nếu chạy Chromium trong image/container và giữ profile volume; nặng và cần nhiều RAM |
| CookieCloud tự host | Được; thêm server + adapter | Được; thêm container/service + adapter |

Kết luận: **một kiến trúc extension + endpoint nội bộ dùng được cho cả hai cách triển khai**, không phụ thuộc việc bot ở native hay Docker. Chỉ cần đảm bảo endpoint chỉ expose trên loopback của host (`127.0.0.1:8787`), không public ra LAN/Internet và không đặt sau reverse proxy; thiết kế không dùng token, phù hợp với máy single-owner.

## 3. Thực tế vòng đời cookie và các lưu ý nền tảng

- **Không phải OAuth refresh token**: cookie phiên (`xs`/`c_user` của Facebook, `sessionid` của Threads…) là credential trình duyệt; không có endpoint refresh token chuẩn cho các nền tảng này. Extension chỉ đồng bộ giá trị mới nhất khi trình duyệt còn phiên hợp lệ. Khi trình duyệt đăng xuất/bị thu hồi phiên, phải đăng nhập lại; không lưu mật khẩu để tự đăng nhập vì dễ vướng 2FA/checkpoint và tăng rủi ro bảo mật.
- **Cookie có thể bị xoay vòng/đổi giá trị**: nghe `chrome.cookies.onChanged` giúp bắt thay đổi gần thời gian thực; alarm 5 phút bù khi worker bị tắt. Loại bỏ cookie UI biến động (`wd`, `presence`, `dpr`) khỏi cả trigger lẫn payload để alarm định kỳ không phá cơ chế bỏ qua payload trùng và no-op phía bot.
- **Chỉ đồng bộ cookie của đúng domain**: Facebook dùng `.facebook.com` / `www.facebook.com`; Threads dùng `.threads.com` / `www.threads.com` (kinh nghiệm smoke trong repo: cookie Threads đọc từ Chrome profile là cần thiết cho bài login-wall; URL validate Threads phải dùng dạng đầy đủ `https://www.threads.com/...` hoặc `https://threads.com/...`, không dùng `threads.net`). Không gộp lẫn cookie giữa các domain hoặc giữa nhiều tài khoản.
- **IP/thiết bị**: cookie phiên Meta rất nhạy với IP/device; nếu Chrome đi mạng nhà mà server bot đi VPS/proxy khác thì dễ bị checkpoint dù cookie đúng. Bot chạy cùng máy hoặc cùng egress/proxy với Chrome là ổn định nhất. Đây là kinh nghiệm vận hành, không phải tài liệu chính thức của nền tảng.
- **Validate trước khi thay**: giữ cookie cũ, thử cookie mới bằng `ParseService.test_cookie(..., record_health=False)` (metadata-only, không ghi lệch `CookieHealth`); phân loại rõ lỗi từ chối cookie (`422`) vs lỗi hạ tầng/HTTP 429/5xx (`503`) bằng cách duyệt toàn bộ chuỗi `__cause__`/`__context__`; chỉ khi thành công mới thay vào pool.
- **Bảo mật**: cookie = quyền truy cập tài khoản. Endpoint chỉ mở trên loopback host (`127.0.0.1:8787`); không dùng token mà dựa vào ranh giới máy single-owner và loopback, kiểm `Host`/`Origin`, parser HTTP nghiêm ngặt giới hạn header ≤ 16 KiB và body ≤ 64 KiB, timeout đọc, kiểm schema cookie và cookie phiên bắt buộc (`c_user`+`xs` cho facebook, `sessionid` cho threads), validate metadata-only trước khi thay. Không log cookie/body (redaction qua `utils/redaction.py` vẫn che cookie, thông tin proxy và `Bearer` nếu có), không đưa `BOT_TOKEN` vào extension. Không public endpoint ra `0.0.0.0`/LAN/Internet, không expose qua reverse proxy.
- **Giới hạn tự nhiên**: extension chỉ chạy khi Chrome đang chạy profile có cài extension (alarms có thể bỏ lỡ nếu Chrome đóng; lần mở sau sẽ đồng bộ bù); service worker MV3 có thể bị Chrome terminate bất kỳ lúc nào; cookie `HttpOnly` đọc được nhờ `chrome.cookies` nhưng cần người dùng cấp quyền cài extension + host permissions.

## 4. Thiết kế chốt cho repo này (đồng bộ với ADR-0007 và Issue #10)

1. **Extension MV3** (`extension/cookie-sync/`):
   - `manifest.json`: `permissions: ["cookies", "alarms", "storage"]`; `host_permissions: ["https://*.facebook.com/*", "https://*.threads.com/*", "http://127.0.0.1/*"]` (miễn CORS preflight trong MV3 service worker); `"incognito": "not_allowed"`.
   - Background service worker: alarm 5 phút (chỉ tạo khi chưa có) + `chrome.cookies.onChanged` debounce 3–5 giây (bỏ qua và lọc khỏi payload các cookie UI `wd`, `presence`, `dpr`) + reconcile khi khởi động Chrome + sync thủ công từ popup (`Sync now`), gom in-flight theo từng nền tảng độc lập.
   - Popup nhỏ chỉ có nút `Sync now` và hiển thị trạng thái lần sync gần nhất; không có trường endpoint/token, không lưu token, không hiển thị cookie.
   - Payload: `{"platform": "facebook" | "threads", "cookies": "name=value; ..."}` gửi `POST http://127.0.0.1:8787/cookie-sync`, không kèm `Authorization`/token.
2. **Endpoint trong bot** (tự bật sau khi Bot khởi động thành công, hiện theo dõi tại `#10`–`#15`):
- Native bind cố định `127.0.0.1:8787` và bỏ qua biến môi trường host/port/token cũ; trong Docker chỉ cờ lệnh tường minh `--cookie-sync-bind-all` mới bind `0.0.0.0`, đồng thời publish cố định `127.0.0.1:8787:8787` trong `docker-compose.yaml`; không public ra LAN/Internet. Không cần cấu hình token, cổng hay host trong `.env`; `COOKIE_SYNC_TEST_URLS` vẫn là JSON tùy chọn (để trống = `{}`, URL phải cần đăng nhập, Threads phải đủ `https://www.threads.com/...` hoặc `https://threads.com/...`): sau khi Bot ghi nhận lỗi do Cookie (Facebook: lỗi cần đăng nhập/xác thực; Threads: lỗi parse gắn Cookie) thì ưu tiên `last_failed_url(platform)`, còn fresh start/restart trước khi có link lỗi do Cookie thì Cookie đã đổi cần ít nhất một URL cấu hình cho platform đó, nếu không sẽ trả lỗi validation-unavailable/not-configured và giữ nguyên Cookie cũ.
   - Khởi động ở cuối `Bot.start()` sau khi set menu xong; dừng trước tiên trong `Bot.stop()` `try/finally` trước khi đóng Telegram/DB.
   - Kiểm tra tuần tự: header ≤ 16 KiB (`413`) → `Host`/`Origin` (`400`) → path `/cookie-sync` không query (`404`) → `POST` (`405`) → framing/`Content-Length`/body ≤ 64 KiB (`400`/`413`) → JSON/schema + strict cookie parser (`c_user`+`xs` cho `facebook`, `sessionid` cho `threads`, `400`).
   - Validate bằng `ParseService.test_cookie(..., record_health=False)` trên `last_failed_url(platform)` (nếu hợp lệ) hoặc `COOKIE_SYNC_TEST_URLS[platform]`, fallback đúng 1 lần sang URL cấu hình khi gặp `422` (không fallback khi `503`), rồi gọi `platform_config_service.edit(...)` thay `platforms[platform].cookies` thành `[normalized_cookie]` (không đụng `data/config/access.yaml`, proxy hay nền tảng khác) và `cookie_health.record_success(normalized_cookie, platform_id=platform)` sau `edit` để tránh `prune()` xóa mất bản ghi thành công và xóa `last_failed_url`.
   - Log chỉ gồm metadata đã sanitize qua `utils/redaction.py`; không ghi body hay cookie.
3. **Fallback**: giữ nguyên luồng thủ công `/admin` và alert `CookieHealth` (sau 3 lỗi) để khi extension chưa chạy/đăng xuất vẫn thay cookie tay được.

## 5. Những điều chưa kiểm chứng / rủi ro còn lại

- Báo cáo là nghiên cứu tài liệu + thiết kế kiến trúc chốt trước triển khai (`#11`–`#15`), chưa cài thử extension/endpoint trên Chrome thực tế.
- Chrome Web Store/Google có thể thay đổi chính sách extension hoặc cơ chế mã hóa cookie trong tương lai; cần kiểm tra lại khi triển khai.
- Không có cách tự động vượt qua 2FA/checkpoint/đăng nhập lại; mọi thiết kế chỉ đồng bộ phiên đang hoạt động.
- CookieCloud và các extension bên thứ ba khác có thể thay đổi API/định dạng; nếu dùng phải ghim phiên bản và tự host.

## Nguồn

1. Chrome for Developers — `chrome.cookies` API (cập nhật 2026-10-29): <https://developer.chrome.com/docs/extensions/reference/api/cookies>
2. Chrome for Developers — The extension service worker lifecycle: <https://developer.chrome.com/docs/extensions/develop/concepts/service-workers/lifecycle>
3. Chrome for Developers — What's new in Chrome extensions (alarm tối thiểu 30 giây từ Chrome 120): <https://developer.chrome.com/docs/extensions/whats-new>
4. yt-dlp — README (Cookies / `--cookies`, `--cookies-from-browser`): <https://github.com/yt-dlp/yt-dlp/blob/master/README.md>
5. yt-dlp issue #15401 — `--cookies-from-browser` Chrome v20 cookie decryption trên Windows: <https://github.com/yt-dlp/yt-dlp/issues/15401>
6. yt-dlp issue #7271 — `Permission denied` khi Chrome/Chromium đang mở trên Windows: <https://github.com/yt-dlp/yt-dlp/issues/7271>
7. Google Online Security Blog (2024-07-30) — Improving the security of Chrome cookies on Windows (App-Bound Encryption từ Chrome 127): <https://security.googleblog.com/2024/07/improving-security-of-chrome-cookies-on.html>
8. Playwright — Authentication (`storageState`, cảnh báo bảo mật): <https://playwright.dev/docs/auth>
9. Playwright API — `browserType.launchPersistentContext`: <https://playwright.dev/docs/api/class-browsertype#browser-type-launch-persistent-context>
10. easychen/CookieCloud — README: <https://github.com/easychen/CookieCloud>
11. easychen/CookieCloud — Releases: <https://github.com/easychen/CookieCloud/releases>
