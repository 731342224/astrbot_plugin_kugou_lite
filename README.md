# AstrBot 酷狗概念版点歌插件 (`astrbot_plugin_kugou_lite`)

一款专为 **Telegram 私聊** 打造的 **酷狗概念版（Kugou Lite）** AstrBot 点歌与个人歌单插件。

**纯 Python 内置直连**，无需额外部署 Node.js 或第三方 API 中转服务；通过 AstrBot WebUI 可视化控制面板扫码登录并勾选开放歌单，即可在 Telegram 私聊中用自然语言或快捷指令直接发送带封面与 ID3 标签的原生音频卡片。

---

## 核心特性

- **开箱即用（纯 Python 直连）**：内置酷狗概念版设备指纹注册、签名与加解密协议，装完插件即可在 WebUI 扫码登录。
- **WebUI 可视化控制面板**：
  - 支持亮/暗双主题自动适配，无 Node.js 运行时依赖。
  - 支持 SSE 实时扫码状态流（等待扫码 → 手机确认 → 登录成功）。
  - 实时展示酷狗 VIP 类型、到期时间与剩余时长，支持**每日定时自动检测无 VIP 签到**及面板一键手动签到领 VIP。
  - 支持同步自建与收藏歌单，并通过开关精确控制哪些歌单开放给 Bot 与大模型。
  - 支持查看本地 MP3 缓存占用、LRU 自动淘汰与一键清理。
- **Telegram 原生播放器卡片**：下载音频后在后台线程自动压缩封面缩略图（JPEG ≤ 320×320px、< 200KB）并写入标准 ID3v2 标签（歌名/歌手/专辑/封面），通过 Telegram 原生 `sendAudio` 直发 MP3。
- **低 Token 消耗且不破坏 Prompt Cache**：
  - 仅注册 **1 个**静态工具 `kugou_music`，不修改 `system_prompt`，保持大模型提示词前缀缓存稳定命中。
  - `get_songs` 单次最多返回 40 首极简 `歌名 - 歌手` 列表，绝不向模型暴露 `hash`、链接等冗余字段。
- **Token 自动续期与告警**：自动定期续期登录凭证，登录失效或自动签到多次失败时支持 Telegram 私聊提醒管理员。
- **高音质与歌词支持**：支持 `320` / `128` / `flac` 优先音质（配合 `hq_hash` / `sq_hash` 与 48MB 自动降级），并发下载音频、封面与 LRC/KRC 歌词并写入对应容器标签。
- **智能搜歌与防重**：优先检索已开放的个人歌单，未命中或全部灰歌时自动全网搜歌（英文词边界过滤 DJ/伴奏/Live/翻唱）；支持「换个版本」切换候选及最近 20 首随机去重。
- **严格平台隔离**：仅响应 **Telegram 私聊**，自动忽略群聊、频道及其他平台消息，支持配置仅限 AstrBot 管理员使用。

---

## 环境要求

- **AstrBot**：`>= 4.16.0, < 5.0`
- **支持平台**：`telegram`（仅限 Telegram 私聊）
- **Python 依赖**（由 AstrBot 自动安装，见 `requirements.txt`）：
  `aiohttp`、`mutagen`、`Pillow`、`cryptography`、`qrcode`

---

## 安装方式

### 方式一：WebUI 上传安装（推荐）
1. 前往 [Releases](https://github.com/731342224/astrbot_plugin_kugou_lite/releases) 下载最新的插件压缩包（如 `astrbot_plugin_kugou_lite_v1.4.0.zip`）。
2. 打开 **AstrBot 管理后台 → 插件 → 安装插件 → 上传压缩包**。
3. 等待依赖安装完成并重载插件。

### 方式二：Git 克隆安装
```bash
cd <你的 AstrBot 目录>/data/plugins
git clone https://github.com/731342224/astrbot_plugin_kugou_lite.git
```
重启 AstrBot 后自动加载。

---

## 快速上手

1. 打开 **AstrBot 管理后台 → 插件管理 → 酷狗概念版点歌 → 打开控制台视图**。
2. 点击 **「扫码登录」**，使用手机 **「酷狗概念版」App** 扫描二维码并在手机端确认。
3. 登录成功后自动同步你的自建与收藏歌单，打开右侧开关选择要开放给 Bot 的歌单。
4. 在 **Telegram 私聊** 中向 Bot 发消息即可：
   - **自然语言点歌**：`帮我放一首晴天`、`从开车歌单里随机放一首歌`、`看看我歌单里有什么歌`
   - **切换版本**：`不对，换个版本`
   - **0-Token 快捷指令**：
     - `/点歌 <歌名或歌手>`
     - `/随机 [歌单名]`
     - `/换版本` 或 `/换一首`
     - `/歌单 [歌单名]`
     - `/歌词 [歌名]`
     - `/签到`（手动领取当日 VIP 并查看到期时间）

---

## 插件配置项说明

在 **AstrBot 插件设置** 中可调整以下参数：

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `max_cache_mb` | int | `500` | 本地 MP3 缓存容量上限（MB），超出后按 LRU 自动淘汰最旧文件 |
| `playlist_sync_hours` | int | `6` | 个人歌单自动静默增量同步间隔（小时） |
| `playlist_admin_only` | bool | `true` | 开启后仅限 AstrBot 管理员在 Telegram 私聊使用 |
| `filter_noise_versions` | bool | `true` | 全网搜歌时默认过滤 DJ / 伴奏 / Live / 翻唱（明确搜这些词时不拦截） |
| `auto_vip_checkin` | bool | `true` | 开启每日定时自动签到领 VIP（支持配置修改热生效与开机补签） |
| `vip_checkin_time` | string | `"08:30"` | 每日基准签到时间（北京时间 `HH:MM`） |
| `vip_checkin_jitter_minutes` | int | `15` | 签到时间随机抖动（分钟）；填 `0` 为严格准点固定签到 |
| `vip_checkin_strategy` | string | `"daily"` | `daily`：每日无缝续期；`when_expiring`：仅无 VIP 或临期不足 24h 签到 |
| `auto_vip_upgrade` | bool | `true` | 每日签到领取 1 天概念版 VIP 后尝试顺带升级畅听权益 |
| `preferred_quality` | string | `"320"` | 优先下载音质（`320` / `128` / `flac`，超 48MB 自动逐级降级） |
| `embed_lyrics` | bool | `true` | 下载音频时自动拉取并内嵌歌词到文件标签 |
| `notify_admin_on_vip_error` | bool | `true` | 登录失效或自动 VIP 签到多次失败时私聊提醒管理员 |

---

## 前端面板二次开发（可选）

插件运行本身 **不需要 Node.js**，控制面板已预构建为纯静态文件存放在 `views/panel/`。如需修改前端界面：

```bash
cd frontend_src
npm install
npm run build
```

构建产物会自动输出至 `../views/panel/`（使用相对路径 `./assets/...`，切勿改为绝对路径 `/assets/...`）。

---

## 免责声明

本插件仅供个人学习与技术交流使用，请勿用于任何商业用途或大规模分发音频资源。歌曲版权归原版权方与酷狗音乐所有，请支持正版音乐。
