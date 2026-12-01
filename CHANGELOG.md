# 更新日志 (Changelog)

所有版本的重要变更都会记录在本文件中。版本号遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/) 规范。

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
