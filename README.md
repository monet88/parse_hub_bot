<div align="center">

# 🔗 ParseHubBot

**Telegram 多平台聚合解析机器人**

<p align="center">
  <a href="https://github.com/z-mio/Parse_Hub_Bot/blob/main/LICENSE">
    <img src="https://img.shields.io/github/license/z-mio/Parse_Hub_Bot?style=flat-square&color=5D6D7E" alt="License">
  </a>
  <a href="https://www.python.org/">
    <img src="https://img.shields.io/badge/Python-3.12+-blue?style=flat-square&logo=python&logoColor=white" alt="Python">
  </a>
  <a href="https://t.me/ParseHubot">
    <img src="https://img.shields.io/badge/Telegram-Bot-2CA5E0?style=flat-square&logo=telegram&logoColor=white" alt="Telegram Bot">
  </a>
  <a href="https://github.com/astral-sh/uv">
    <img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json&style=flat-square" alt="uv">
  </a>
</p>

简体中文 |
[English](README.en.md)

[**🤖 实例演示**](https://t.me/ParseHubot) ·
[**📚 相关项目**](https://github.com/z-mio/ParseHub) ·
[**🐛 问题反馈**](https://github.com/z-mio/Parse_Hub_Bot/issues)

</div>

---

> 官方实例：[@ParseHubot](https://t.me/ParseHubot)

## ✨ 功能特性

- 🎬 **多平台解析** — 抖音、TikTok、小红书、Facebook 视频/Reels、Instagram、Threads、B站、YouTube 等 20+ 主流平台一站搞定；Facebook 采用独立 `yt-dlp` 适配器（支持短链/分享链接、Cookie 作用域隔离与 H.264/MP4 输出）
- 🔐 **私密白名单与按用户缓存隔离** — 支持 `ALLOWED_USER_IDS` 与 `/admin` 在线增删允许用户（支持数字 ID 与直接转发消息，立即生效），缓存与并发去重按 `(user_id, canonical_url)` 隔离
- ⚡ **内联模式** — 在任意聊天窗口输入 `@BotUsername <链接>` 即可解析（内联结果均设为 `is_personal=True`；需在 `@BotFather` 开启 `/setinline` 与 `/setinlinefeedback`）
- 👥 **访客模式** — 在任意聊天内 `@BotUsername` 即可解析
- 🖼️ **Tg 兼容与简洁结果体验** — 自动转码、长图切割、大视频分段；默认自动删除原链接并精简文案，单条媒体附带「Tải chất lượng cao nhất」（含直链过期校验）与「URL gốc」快捷按钮
- 📦 **多种模式** — 在线预览, 原始文件 (`/raw`), 打包下载 (`/zip`), 绕过缓存 (`/jxjx`)
- 🐳 **Docker 部署** — 支持本地 `docker compose up -d --build` 与 GHCR 镜像开箱即用

## 📦 支持平台一览

| 平台            | 视频 | 图文 | 其他                        |
|-----------------|:----:|:----:|-----------------------------|
| **Twitter / X** |  ✅  |  ✅  | 📝 文章                     |
| **Instagram**   |  ✅  |  ✅  |                             |
| **YouTube**     |  ✅  |      | 🎵 音乐                     |
| **Facebook**    |  ✅  |      |                             |
| **Threads**     |  ✅  |  ✅  |                             |
| **Bilibili**    |  ✅  |      | 📝 动态, 🎵 音乐            |
| **抖音**        |  ✅  |  ✅  | ☀️日常                      |
| **TikTok**      |  ✅  |  ✅  |                             |
| **微博**        |  ✅  |  ✅  |                             |
| **小红书**      |  ✅  |  ✅  |                             |
| **贴吧**        |  ✅  |  ✅  |                             |
| **微信公众号**  |      |  ✅  |                             |
| **微信视频号**  |  ✅  |      |                             |
| **快手**        |  ✅  |  ✅  |                             |
| **酷安**        |      |  ✅  |                             |
| **皮皮虾**      |  ✅  |  ✅  |                             |
| **最右**        |  ✅  |  ✅  |                             |
| **小黑盒**      |  ✅  |  ✅  |                             |
| **Snapchat**    |  ✅  |      |                             |
| **知乎**        |  ✅  |  ✅  | 🐶 问答, 专栏, 圈子, 日报   |
| **豆瓣**        |  ✅  |  ✅  | 👥 小组话题                 |
| **Bangumi**     |      |  ✅  | 💬 条目讨论, 日志, 小组话题 |
| **今日头条**    |  ✅  |  ✅  | 📰 文章, 微头条             |
| **Medium**      |  ✅  |  ✅  | 📰 文章                     |
| **煎蛋**        |      |  ✅  | 📰 文章, 💬 话题            |

> 🔧 更多平台持续接入中...

## 🚀 快速开始

### 🐳 Docker 运行 (推荐)

使用仓库自带 `docker-compose.yaml` 本地构建运行（推荐）：

```bash
cp .env.exa .env   # 填入 API_ID / API_HASH / BOT_TOKEN / ADMIN_IDS
docker compose up -d --build
```

或直接拉取镜像运行：

```bash
mkdir parse_hub_bot && cd parse_hub_bot

docker run -d \
  --restart=always \
  -e API_ID=你的API_ID \
  -e API_HASH=你的API_HASH \
  -e BOT_TOKEN=你的BOT_TOKEN \
  -e ADMIN_IDS=你的TG用户ID \
  -v ./logs:/app/logs \
  -v ./data:/app/data \
  --name parse-hub-bot \
  ghcr.io/monet88/parse_hub_bot:latest
```

### 💻 源码运行

```bash
uv sync
uv run bot.py
```

---

## ⚙️ 配置说明

- **环境变量:** 基础配置
- **平台配置 (可选):** 平台代理和 Cookie

### 📝 环境变量

```dotenv
# ✅ 必填
API_ID=        # Telegram API ID，登录 https://my.telegram.org 获取
API_HASH=      # Telegram API Hash，同上获取
BOT_TOKEN=     # 机器人 Token，向 @BotFather 申请

# 🔲 可选
BOT_PROXY=     # Bot 连接 TG 使用的代理，例：http://127.0.0.1:7890
ADMIN_IDS=     # 管理员的 TG 用户 ID，逗号分隔，例：123456789,987654321
               # 管理员可私聊使用 /admin 管理平台配置与允许用户，并接收 Cookie 失效告警
ALLOWED_USER_IDS= # 允许使用解析、内联、游客和用户设置的 TG 用户 ID，逗号分隔，例：123456789,987654321
                  # 会与 /admin 面板写入的 data/config/access.yaml 合并生效
                  # 两者都为空时回退到 ADMIN_IDS；全部为空时拒绝所有解析请求
                  # 管理员身份只控制 /admin 管理面板，不会绕过非空的允许用户列表
```

> 💡 如需使用内联模式（`@BotUsername <链接>`），请在 `@BotFather` 中对机器人依次开启 `/setinline` 和 `/setinlinefeedback`（设为 `Enabled`，用于未命中缓存时的视频下载与替换）。

### 🌐 平台与访问管理

用于为各解析平台单独配置 **代理**、**Cookie**，以及在线管理 **允许用户**，推荐通过 `/admin` 在线操作，修改后立即生效，无需重启。

#### 🛠️ 在线管理

1. 在 `.env` 中填写 `ADMIN_IDS`
2. 私聊 Bot 发送 `/admin` 打开配置面板

- **允许用户 (`👥 允许用户`)** — 查看当前允许使用的用户，支持直接输入数字 ID（逗号/空格/换行批量添加）或转发目标用户消息自动提取 ID，支持勾选删除并持久化到 `data/config/access.yaml`（立即生效，无需重启）
- **全局默认代理** — 设置解析 / 下载的默认代理池
- **平台配置** — 按平台选择代理模式（全局 / 专用 / 直连），管理专用代理池和 Cookie
- **一键测试** — 测试代理连通性；发送链接，用所选 Cookie 逐条解析验证是否可用（支持 Facebook 短链与分享链接）
- **失效告警** — Cookie 连续解析失败 3 次时通知管理员，可直接跳转更换并用原链接重试（所有错误日志与回复自动脱敏 Cookie 与代理密码）
- **导入 / 导出** — 导出完整平台配置备份，导入文件或 YAML 整份替换；手动改过 `platform_config.yaml` 或 `access.yaml` 后点「重载配置」生效

### 🔀 代理优先级

解析代理和下载代理各自遵循相同的优先级逻辑：

```
禁用代理 (disable_*_proxy: true)
  ↓ 未禁用
平台专用代理 (parser_proxies / downloader_proxies)
  ↓ 未配置
全局默认代理 (default_parser_proxies / default_downloader_proxies)
  ↓ 未配置
直连（不使用代理）
```

> 💡 当代理池中有多个地址时，每次请求会 **随机选取**一个

### 🍪 支持 Cookie 的平台

- `Facebook`（仅视频 / Reels，通过独立 `yt-dlp` 适配器使用 `.facebook.com` 作用域 Cookie）
- `Twitter / X`
- `Instagram`
- `Threads`
- `YouTube`
- `Bilibili`
- `抖音`
- `TikTok`
- `快手`
- `小红书`
- `知乎`
- `豆瓣`
- `微信视频号`（需要填腾讯元宝 yuanbao.tencent.com 登录后的 Cookie）

### 🔄 Cookie 同步（Chrome 扩展）

Facebook 和 Threads 的 Cookie 可以通过仓库内的未打包 Chrome MV3 扩展 `extension/cookie-sync/` 自动同步：扩展读取已登录 Chrome 配置中的会话 Cookie，提交到 Bot 的本机回环端点，校验通过后替换 `data/config/platform_config.yaml` 中对应平台的 Cookie 池。仅支持 `facebook` 与 `threads`；端点随 Bot 启动自动启用，无需 Token、端口或扩展设置，只需加载一次扩展。当某平台已在配置中存有 Cookie 且 Bot 因该 Cookie 失效而解析失败（Facebook 为需要登录/鉴权失败，Threads 为带 Cookie 的解析失败）时，校验会自动优先使用该最近失败链接（包括 Facebook 短链/分享链接解析失败时记录的链接）；全新安装尚无 Cookie，或重启后尚未产生此类失败链接时，若需要用已变化的 Cookie 主动校验同步，仍需先通过 `/admin` 放入种子 Cookie 或按下方说明配置可选校验链接。

#### 使用

1. 启动 Bot（见下方「启动方式」）。Bot 启动成功后，同步端点自动在 `127.0.0.1:8787` 监听。
2. 在 Chrome 打开 `chrome://extensions`，开启「开发者模式」，点击「加载已解压的扩展程序」，选择仓库中的 `extension/cookie-sync/` 目录（只需加载一次）。
3. 点击工具栏中的扩展图标，在弹窗点 **Sync now**。扩展固定向 `http://127.0.0.1:8787/cookie-sync` 提交，无需填写任何设置。

#### 启动方式

- **原生运行**：`uv sync` 后执行 `uv run bot.py`。Bot 启动成功后自动在 `127.0.0.1:8787` 监听，无需其他配置。宿主回环的 `8787` 端口必须空闲；若被占用，绑定失败会中止启动并触发已启动资源的清理。
- **Docker Compose（推荐）**：执行 `docker compose up -d --build`。`docker-compose.yaml` 通过容器命令 `--cookie-sync-bind-all` 让容器内只在 Docker 转发时监听 `0.0.0.0`，并将端口固定发布为 `127.0.0.1:8787:8787`；宿主机只绑定 `127.0.0.1`，不会暴露到局域网或公网。原生运行不读取任何主机绑定环境变量，始终绑定 `127.0.0.1`。
- **`docker run`**：需要 Cookie 同步时添加 `-p 127.0.0.1:8787:8787`，并在镜像名后执行 `python bot.py --cookie-sync-bind-all`，即可在宿主机 `127.0.0.1:8787` 访问。

> 🔒 本地信任边界：同步端点面向单人使用的本机环境，仅通过宿主机回环地址 `127.0.0.1:8787` 访问，不需要 Token；端点仍会校验 `Host`/`Origin`、严格限制请求头与请求体的大小和格式、校验 Cookie 结构与会话字段，并在替换前做仅元数据校验。请不要把端口发布到 `0.0.0.0` 或公网，也不要经反向代理暴露。

#### 可选：校验链接

`COOKIE_SYNC_TEST_URLS` 在正常恢复流程中可留空：当 Bot 已记录该平台由 Cookie 引起的解析失败（Facebook 为需要登录/鉴权失败，Threads 为带 Cookie 的解析失败）时，校验会自动优先使用最近一次失败的链接。全新启动或重启后尚未产生失败链接、且 Cookie 已变化时，需要为对应平台配置至少一个校验链接才能主动校验同步；否则 **Sync now** 会返回“验证不可用/未配置”的脱敏提示，并保留旧 Cookie 不变。配置方式是在 `.env` 中设置 `平台 ID -> URL` 的 JSON 对象（如 `'{"facebook":"https://www.facebook.com/...","threads":"https://www.threads.com/@user/post/..."}'`），留空或未设置等同 `{}`。链接必须指向需要登录才能访问的真实内容页，公开页面无法验证 Cookie；Threads 链接必须是完整的 `https://www.threads.com/...` 或 `https://threads.com/...`，不支持 `threads.net` 或不带协议的 `threads.com/...`。

#### 校验、回退与限制

- 只有校验通过的新 Cookie 才会替换对应平台的 Cookie 池；校验失败或服务不可用时保留原 Cookie，扩展弹窗仅显示脱敏后的结果。Cookie 同步不会修改 `data/config/access.yaml`（`/admin` 的「允许用户」），允许用户配置不受影响；也不会改动代理或其他平台配置。
- 手动回退方式保持不变：仍可在 `/admin` 手动替换 Cookie 并用「一键测试」验证；**失效告警**（Cookie health）仍会在 Cookie 连续解析失败 3 次时通知管理员。
- 自动触发只会在浏览器 Cookie payload 变化时提交；如果只是 Bot 侧配置变化（例如在 `/admin` 替换 Cookie、重置 `platform_config.yaml`，或 Cookie health 进入失败状态）而浏览器 Cookie 没变，自动触发会跳过相同 payload，请手动点一次 **Sync now** 重新推送。
- Cookie 同步只复制当前 Chrome 已登录的会话 Cookie，不能登录、不能创建 refresh token，也不能自动续期已过期的浏览器会话；浏览器会话失效时需在 Chrome 重新登录。Chrome 未运行时不会同步，重新打开后补同步；扩展还会在相关 Cookie 变化（约 4 秒防抖）和每 5 分钟定时检查时同步。

<details>
<summary>📄 手动编辑配置文件</summary>

配置文件位于 `data/config/platform_config.yaml`（动态允许用户位于 `data/config/access.yaml`，格式为 `allowed_user_ids: [123456789]`），也可以直接编辑，修改后在 `/admin` 点「重载配置」或重启 Bot 生效。

```yaml
# ═══════════════════════ 全局默认代理 ═══════════════════════
# 当某平台未单独配置代理时，会使用全局默认代理
# 支持填写单个地址(字符串)或多个地址(列表，随机选取)
# 支持 http://、https://、socks5://、socks5h:// 协议

default_parser_proxies: http://127.0.0.1:7890        # 解析代理（单个）
default_downloader_proxies: # 下载代理（代理池）
  - http://127.0.0.1:7890
  - http://127.0.0.1:7891

# ═══════════════════════ 平台独立配置 ═══════════════════════
platforms:
  <platform_id>: # 平台 ID，见下方支持列表
    disable_parser_proxy: false          # 是否禁用解析代理（直连）
    disable_downloader_proxy: false      # 是否禁用下载代理（直连）
    parser_proxies: # 该平台专用解析代理池
      - http://proxy1:port
    downloader_proxies: # 该平台专用下载代理池
      - http://proxy2:port
    cookies: # 该平台 Cookie 列表（随机选取）
      - "cookie_string_1"
      - "cookie_string_2"
```

#### 🔑 支持的平台 ID

`<platform_id>` 必须是以下合法的平台 ID：

| 平台 ID           | 对应平台    | 平台 ID     | 对应平台   |
|:------------------|:------------|:------------|:-----------|
| `twitter`         | Twitter / X | `instagram` | Instagram  |
| `youtube`         | YouTube     | `facebook`  | Facebook   |
| `threads`         | Threads     | `bilibili`  | 哔哩哔哩   |
| `douyin`          | 抖音        | `tiktok`    | TikTok     |
| `weibo`           | 微博        | `xhs`       | 小红书     |
| `tieba`           | 百度贴吧    | `weixin`    | 微信公众号 |
| `weixin_channels` | 微信视频号  | `kuaishou`  | 快手       |
| `coolapk`         | 酷安        | `pipix`     | 皮皮虾     |
| `zuiyou`          | 最右        | `xiaoheihe` | 小黑盒     |
| `snapchat`        | Snapchat    | `zhihu`     | 知乎       |
| `douban`          | 豆瓣        | `bangumi`   | Bangumi    |
| `toutiao`         | 今日头条    | `medium`    | Medium     |
| `jandan`          | 煎蛋        |             |            |

#### 📌 配置示例

##### 示例 1：国内平台直连，海外平台走代理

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

##### 示例 2：Twitter 配置 Cookie + 使用全局代理

```yaml
default_parser_proxies: http://127.0.0.1:7890
default_downloader_proxies: http://127.0.0.1:7890

platforms:
  twitter:
    cookies:
      - "auth_token=your_token_here; ct0=your_ct0_here"
```

##### 示例 3：YouTube 使用独立代理池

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

##### 示例 4：B站指定 Cookie 轮换 + 解析直连 + 下载走代理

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

## 🤝 参与贡献

欢迎提交 Pull Request 或 Issue!

- 核心解析相关请前往 [ParseHub](https://github.com/z-mio/ParseHub)
- Bug 反馈请附上相关 URL 和日志信息

### 开发规范

执行 `uv sync` 后，提交代码前运行完整本地检查:

```bash
uv run python scripts/check.py
```

该命令会运行 `ruff check`、`mypy`、`pytest`、扩展的 `node --test`，以及脱敏的 Docker Compose 契约检查。`.env` 含真实密钥时，请使用 `uv run python scripts/check_compose.py`，不要直接打印 `docker compose config` 的完整输出。

## 📄 开源协议

本项目基于 [MIT License](LICENSE) 协议开源

---

<div align="center">

**如果这个项目对你有帮助，欢迎点个 ⭐ Star!**

</div>
