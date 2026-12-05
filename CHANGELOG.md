# 更新日志 (Changelog)

所有版本的重要变更都会记录在本文件中。版本号遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/) 规范。

## [v1.3.0] - 2026-12-05

### 新增 (Added)
- **自定义固定时间与抖动窗口签到**：用 `vip_checkin_time`（默认 `"08:30"`）与 `vip_checkin_jitter_minutes`（默认 `15`）替代原整数小时配置。设为 `0` 即每天严格准点固定签到，设为 `N` 则每天在 `[HH:MM, HH:MM+N分钟]` 内随机触发。
- **每日无缝续期策略**：新增 `vip_checkin_strategy` 配置项，默认为 `daily`（当日未签则按时直接领取 1 天概念版 VIP，彻底避免夜间断档），也支持切换为 `when_expiring`（仅无 VIP 或临期不足 24h 时签）。
- **配置热生效与开机补签**：调度器改为轻量心跳轮询，修改时间或抖动设置无需重启插件即自动重算排期；若开机时已过今日基准时间且尚未签到，将自动补签一次。
- **WebUI 下次签到排期展示**：控制面板 VIP 状态条新增「下次自动签到时间」与当前固定/抖动模式显示。
- **插件图标**：新增 `logo.png`（256×256），可在 AstrBot 插件卡片展示专属图标。

## [v1.2.1] - 2026-12-03

### 优化与规范 (Changed)
- **完善 GitHub 仓库元数据**：在 `metadata.yaml` 补充 `repo` 仓库地址与 `author: "731342224"`，同步更新 `README.md` 中的 GitHub Releases 与 `git clone` 安装指引。
- **开源协议与仓库结构清理**：新增 MIT `LICENSE` 文件，清理非必需的构建/缓存目录，确保仓库目录可直接推送至 GitHub。
- **版本化压缩包命名**：发布安装包命名规范调整为 `astrbot_plugin_kugou_lite_v<版本号>.zip`。

## [v1.2.0] - 2026-12-03

### 新增 (Added)
- **VIP 状态查询与每日定时自动签到**：
  - 接入酷狗概念版 VIP 状态查询（`/v1/get_union_vip`）与每日签到领 1 天 VIP（`/youth/v1/recharge/receive_vip_listen_song`），支持可选自动升级畅听权益（`/youth/v1/listen_song/upgrade_vip_reward`）。
  - 新增后台每日定时检测任务（按北京时间设定小时 + 随机 1~15 分钟抖动），仅在检测到无 VIP 或距到期不足 2 小时且当日未签到时静默执行，避免盲刷风控与重复请求。
  - 新增配置项 `auto_vip_checkin`、`vip_checkin_hour` 与 `auto_vip_upgrade`。
- **WebUI VIP 展示与手动签到**：账号卡片新增 VIP 徽章、到期时间与剩余时长倒计时展示，并提供「立即签到领 VIP」手动触发按钮。

## [v1.1.1] - 2026-12-01

### 修复 (Fixed)
- **修复 `/v5/url` 音频取链 `err signature` 报错**：移除误加的 `not_signature=True`，使 `/v5/url` 正确同时携带 `key` 密钥与 Android `signature` 签名。
- **优化音质/试听降级容错**：当 `320k` 音质返回权限或非网络错误时，自动降级尝试 `128k` 与试听片段兜底。

## [v1.1.0] - 2026-12-01

### 新增 (Added)
- **纯 Python 内置直连协议**：新增 `core/kugou_crypto.py`，完整内置酷狗概念版（`appid=3116`）设备注册、RSA/AES 加解密、Android/Web 签名与本地 PNG 二维码生成，安装插件即可开箱即用，彻底移除对外部 Node.js `KuGouMusicApi` 服务的依赖。
- **平台兼容声明**：在 `metadata.yaml` 中添加 `support_platforms: [telegram]`，AstrBot WebUI 插件卡片可直接展示 Telegram 平台支持徽章。
- **Git 项目文档**：新增 `README.md` 与 `CHANGELOG.md`。

### 优化 (Changed & Fixed)
- **WebUI 控制面板**：将右上角状态卡片升级为「酷狗直连状态」，实时显示连接模式与响应延迟。
- **扫码弹窗报错修复**：修复二维码获取失败时遮罩层与底层文案重叠显示的问题，报错信息更清晰。
- **配置精简**：移除不再需要的 `api_base_url` 配置项。

---

## [v1.0.0] - 2026-12-01

### 新增 (Added)
- **WebUI 可视化控制面板**：提供 Bento Grid 极简风格管理面板，支持 SSE 实时扫码登录、个人歌单同步、歌单开放开关及本地 MP3 缓存查看与一键清理。
- **Telegram 私聊直发原生音频**：支持通过 Telegram 原生 `sendAudio` 发送带歌名、歌手、专辑与 JPEG 封面缩略图（≤ 320×320px、< 200KB）及 ID3v2 标签的 MP3，直接唤起 Telegram 原生播放器。
- **个人歌单缓存与两级搜歌**：支持 6 小时静默增量同步；点歌优先匹配已开放个人歌单，未命中时自动全网搜索并支持过滤 `DJ / 伴奏 / Live / 翻唱` 干扰版本。
- **单一低开销 LLM 工具**：仅注册 1 个 `kugou_music` 工具，`get_songs` 单次最多返回 40 首极简 `歌名 - 歌手` 文本，不破坏大模型提示词前缀缓存。
- **保底 0-Token 指令与防重放**：内置 `/点歌`、`/歌单` 快捷指令，支持「换个版本」切换下一顺位候选与最近 20 首随机点歌去重。
