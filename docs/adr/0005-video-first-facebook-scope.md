# Video-first Facebook scope (amended for Facebook Stories)

The Facebook milestone is video-first for feed content and amended to support authenticated Facebook Stories (`/stories/<bucket>/<token>`):

- **Supported Facebook content:**
  - **Videos and Reels** via the dedicated `yt-dlp` adapter (`services/facebook_video.py`), with a Reel playlist response allowed to select its first usable video entry.
  - **Facebook Stories** (`/stories/<bucket>/<token>`) via the lightweight SSR HTML adapter (`services/facebook_story.py`) using `httpx`, stdlib `ElementTree` DASH MPD parsing, and local `ffmpeg` muxing:
    - **Video stories** (choosing 8-bit H.264 DASH+AAC when strictly higher resolution than progressive HD or when progressive is absent, otherwise progressive MP4, with fresh CDN re-extraction on download).
    - **Reshared-Reel stories** (validating and canonicalizing the referenced Reel URL before delegating to `parse_facebook_video` with the pinned Story cookie while keeping `raw_url` as the Story canonical URL, falling back to the background photo only on `ContentUnavailableError` or `UnsupportedError`).
    - **Photo stories** (full-resolution CDN photo download ranked by quality tier, filtering out cropped thumbnails, static assets, and non-CDN URLs).
  - **Facebook photo posts** (`/<page>/posts/<id|pfbid>`, `/groups/<gid>/posts|permalink/<id|pfbid>`, `/story.php`, `/permalink.php`, including `/share/p/...` after resolution) via the SSR HTML adapter (`services/facebook_photo_post.py`): video-first parsing still runs first via `services/facebook_video.py`; only when `yt-dlp` reports `No video formats found!` does the post fall back to SSR photo extraction (single photo or `all_subattachments` album, filtering out cropped thumbnails, static assets, and non-CDN URLs).
- **Still excluded:** Mixed photo/video feed posts and multi-video feed posts on non-Reel URLs are rejected as unsupported instead of returning one video from a mixed post. Dedicated photo-viewer pages (`/photo.php`), profile-photo browsing, live broadcasts, private groups, and Marketplace remain excluded, and `gallery-dl` remains out of scope.
