from __future__ import annotations

import asyncio
import inspect
import json
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools
from astrbot.api.web import error_response, json_response, request, stream_response

from .core import AudioManager, AudioResult, KugouApiError, KugouAuthError, KugouClient, PlaylistStore

PLUGIN_NAME = "astrbot_plugin_kugou_lite"
_INVALID_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n]+')
_SSE_TIMEOUT_SEC = 180.0
_SSE_POLL_INTERVAL_SEC = 2.0
_MAX_SSE_STREAMS = 5
_MAX_CHECKIN_RETRIES = 3
_CHECKIN_RETRY_MINUTES = 15
_CN_TZ = timezone(timedelta(hours=8))


class _TgSendTimeoutError(KugouApiError):
    """Raised when Telegram send_audio times out to avoid duplicate fallback sends."""


def _sanitize_filename(name: str) -> str:
    cleaned = _INVALID_FILENAME_RE.sub("_", (name or "").strip()).strip(". ")
    return cleaned or "music"


def _read_bytes_sync(path) -> bytes:
    return path.read_bytes()


class KugouLitePlugin(Star):
    """AstrBot plugin for Kugou Lite (Telegram private chat + WebUI control panel)."""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        self.data_dir = StarTools.get_data_dir()

        self.client = KugouClient(data_dir=self.data_dir)
        self.store = PlaylistStore(data_dir=self.data_dir, client=self.client)
        self.audio_mgr = AudioManager(data_dir=self.data_dir, client=self.client)

        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._vip_scheduler_started = False
        self._next_checkin_dt: datetime | None = None
        self._schedule_sig: tuple[bool, int, int, int, str] | None = None
        self._active_sse_count = 0
        self._checkin_retry_date = ""
        self._checkin_retry_count = 0
        self._notified_alerts: set[tuple[str, str]] = set()
        self._register_web_routes()
        try:
            asyncio.get_running_loop()
            self._ensure_vip_scheduler()
        except RuntimeError:
            pass

    async def initialize(self) -> None:
        self._ensure_vip_scheduler()

    def _ensure_vip_scheduler(self) -> None:
        if self._vip_scheduler_started:
            return
        self._vip_scheduler_started = True
        self._sync_schedule_if_changed(allow_catchup=True)
        self._track_task(self._vip_scheduler_loop())

    def _parse_checkin_time(self) -> tuple[int, int]:
        raw = ""
        if hasattr(self.config, "get"):
            raw = str(self.config.get("vip_checkin_time") or "").strip()
        m = re.match(r"^(\d{1,2})\s*[:：]\s*(\d{1,2})$", raw)
        if m:
            hour = max(0, min(23, int(m.group(1))))
            minute = max(0, min(59, int(m.group(2))))
            return hour, minute
        if hasattr(self.config, "get") and "vip_checkin_hour" in self.config:
            return max(0, min(23, self._cfg_int("vip_checkin_hour", 8))), 30
        return 8, 30

    def _get_jitter_minutes(self) -> int:
        return max(0, min(180, self._cfg_int("vip_checkin_jitter_minutes", 15)))

    def _get_checkin_strategy(self) -> str:
        raw = ""
        if hasattr(self.config, "get"):
            raw = str(self.config.get("vip_checkin_strategy") or "daily").strip().lower()
        return "when_expiring" if raw == "when_expiring" else "daily"

    def _get_preferred_quality(self) -> str:
        raw = ""
        if hasattr(self.config, "get"):
            raw = str(self.config.get("preferred_quality") or "320").strip().lower()
        return raw if raw in ("320", "128", "flac") else "320"

    def _get_schedule_signature(self) -> tuple[bool, int, int, int, str]:
        h, m = self._parse_checkin_time()
        return (
            self._cfg_bool("auto_vip_checkin", True),
            h,
            m,
            self._get_jitter_minutes(),
            self._get_checkin_strategy(),
        )

    def _compute_next_checkin(
        self, now_cn: datetime, allow_catchup: bool = False
    ) -> datetime:
        h, m = self._parse_checkin_time()
        jitter = self._get_jitter_minutes()
        base_today = now_cn.replace(hour=h, minute=m, second=0, microsecond=0)
        offset = (
            timedelta(seconds=0)
            if jitter == 0
            else timedelta(seconds=random.randint(0, jitter * 60))
        )

        today_str = now_cn.strftime("%Y-%m-%d")
        already_today = (
            self.client.get_cached_vip().get("last_checkin_date") == today_str
        )

        if not already_today:
            if allow_catchup and now_cn >= base_today:
                return now_cn + timedelta(seconds=15)
            candidate_today = base_today + offset
            if candidate_today > now_cn:
                return candidate_today

        return (base_today + timedelta(days=1)) + offset

    def _sync_schedule_if_changed(self, allow_catchup: bool = False) -> None:
        sig = self._get_schedule_signature()
        if sig == self._schedule_sig and (not sig[0] or self._next_checkin_dt is not None):
            return
        self._schedule_sig = sig
        if not sig[0]:
            self._next_checkin_dt = None
            return
        self._next_checkin_dt = self._compute_next_checkin(
            datetime.now(_CN_TZ), allow_catchup=allow_catchup
        )

    def _build_vip_schedule_info(self) -> dict[str, Any]:
        self._sync_schedule_if_changed(allow_catchup=False)
        h, m = self._parse_checkin_time()
        next_dt = self._next_checkin_dt
        return {
            "enabled": self._cfg_bool("auto_vip_checkin", True),
            "time": f"{h:02d}:{m:02d}",
            "jitter_minutes": self._get_jitter_minutes(),
            "strategy": self._get_checkin_strategy(),
            "auto_upgrade": self._cfg_bool("auto_vip_upgrade", True),
            "next_run_time": next_dt.strftime("%Y-%m-%d %H:%M:%S") if next_dt else "",
            "next_run_timestamp": int(next_dt.timestamp()) if next_dt else 0,
        }

    async def _remember_admin_umo(self, event: AstrMessageEvent) -> None:
        if not self._is_tg_private(event):
            return
        try:
            if not bool(event.is_admin()):
                return
        except Exception:
            return
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if umo:
            await self.client.set_admin_umo(umo)

    async def _notify_admin(self, text: str, dedup_key: str) -> None:
        if not self._cfg_bool("notify_admin_on_vip_error", True):
            return
        umo = self.client.get_admin_umo()
        if not umo:
            return
        today = datetime.now(_CN_TZ).strftime("%Y-%m-%d")
        key = (today, dedup_key)
        if key in self._notified_alerts:
            return
        # Keep only today's alert keys in memory
        self._notified_alerts = {item for item in self._notified_alerts if item[0] == today}
        self._notified_alerts.add(key)
        try:
            await self.context.send_message(umo, MessageChain([Comp.Plain(text)]))
        except Exception as exc:
            logger.debug(f"[kugou_lite] 向管理员推送告警失败: {exc}")

    def _trigger_post_login_catchup(self) -> None:
        if not self._cfg_bool("auto_vip_checkin", True):
            return
        now_cn = datetime.now(_CN_TZ)
        today_str = now_cn.strftime("%Y-%m-%d")
        if self.client.get_cached_vip().get("last_checkin_date") == today_str:
            return
        h, m = self._parse_checkin_time()
        base_today = now_cn.replace(hour=h, minute=m, second=0, microsecond=0)
        if now_cn >= base_today:
            self._next_checkin_dt = now_cn + timedelta(seconds=10)

    async def _run_auto_vip_check(self) -> str:
        if not self._cfg_bool("auto_vip_checkin", True):
            return "ok"
        if not self.client.has_auth():
            return "ok"
        today = datetime.now(_CN_TZ).strftime("%Y-%m-%d")
        try:
            await self.client.maybe_refresh_token(min_interval_hours=72)
            res = await self.client.checkin_daily_vip(
                auto_upgrade=self._cfg_bool("auto_vip_upgrade", True),
                force=False,
                strategy=self._get_checkin_strategy(),
                jitter_minutes=self._get_jitter_minutes(),
            )
            self._checkin_retry_date = today
            self._checkin_retry_count = 0
            if res.get("claimed"):
                logger.info(f"[kugou_lite] 每日自动 VIP 签到完成: {res.get('message')}")
            else:
                logger.debug(f"[kugou_lite] 每日 VIP 检测: {res.get('message')}")
            return "ok"
        except KugouAuthError as exc:
            logger.warning(f"[kugou_lite] 自动 VIP 检测跳过（账号未授权）: {exc}")
            await self._notify_admin(
                "⚠️ 酷狗概念版登录凭证已失效，每日自动 VIP 签到已暂停，请前往 AstrBot WebUI 控制台重新扫码登录。",
                "auth_expired",
            )
            return "ok"
        except Exception as exc:
            if self._checkin_retry_date != today:
                self._checkin_retry_date = today
                self._checkin_retry_count = 0
            self._checkin_retry_count += 1
            if self._checkin_retry_count <= _MAX_CHECKIN_RETRIES:
                logger.warning(
                    f"[kugou_lite] 自动 VIP 签到失败（第 {self._checkin_retry_count}/{_MAX_CHECKIN_RETRIES} 次），"
                    f"{_CHECKIN_RETRY_MINUTES} 分钟后重试: {exc}"
                )
                self._next_checkin_dt = datetime.now(_CN_TZ) + timedelta(
                    minutes=_CHECKIN_RETRY_MINUTES
                )
                return "retry"
            logger.warning(f"[kugou_lite] 自动 VIP 签到重试次数耗尽，明日再试: {exc}")
            await self._notify_admin(
                f"⚠️ 今日酷狗概念版自动 VIP 签到多次失败：{exc}\n可在 Telegram 发送 /签到 或前往 WebUI 手动重试。",
                "checkin_failed",
            )
            return "ok"

    async def _vip_scheduler_loop(self) -> None:
        try:
            self._sync_schedule_if_changed(allow_catchup=True)
            while True:
                await asyncio.sleep(30)
                self._sync_schedule_if_changed(allow_catchup=False)
                if not self._cfg_bool("auto_vip_checkin", True):
                    continue
                now_cn = datetime.now(_CN_TZ)
                if self._next_checkin_dt is None:
                    self._next_checkin_dt = self._compute_next_checkin(
                        now_cn, allow_catchup=False
                    )
                    continue
                if now_cn >= self._next_checkin_dt:
                    outcome = await self._run_auto_vip_check()
                    if outcome != "retry":
                        self._next_checkin_dt = self._compute_next_checkin(
                            datetime.now(_CN_TZ), allow_catchup=False
                        )
        except asyncio.CancelledError:
            raise

    def _cfg_int(self, key: str, default: int) -> int:
        val = self.config.get(key, default) if hasattr(self.config, "get") else default
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    def _cfg_bool(self, key: str, default: bool) -> bool:
        val = self.config.get(key, default) if hasattr(self.config, "get") else default
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val) if val is not None else default

    def _track_task(self, coro) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def terminate(self) -> None:
        tasks = list(self._bg_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.client.close()

    # ------------------------------------------------------------------
    # Platform & Permission Guards
    # ------------------------------------------------------------------

    @staticmethod
    def _is_tg_private(event: AstrMessageEvent) -> bool:
        try:
            return (
                event.get_platform_name() == "telegram"
                and bool(event.is_private_chat())
            )
        except Exception:
            return False

    def _is_allowed_user(self, event: AstrMessageEvent) -> bool:
        if not self._cfg_bool("playlist_admin_only", True):
            return True
        try:
            return bool(event.is_admin())
        except Exception:
            return False

    @staticmethod
    def _get_session_key(event: AstrMessageEvent) -> str:
        for attr in ("unified_msg_origin", "session_id"):
            val = getattr(event, attr, None)
            if callable(val):
                val = val()
            if val:
                return str(val)
        try:
            return str(event.get_sender_id())
        except Exception:
            return "default"

    # ------------------------------------------------------------------
    # Telegram Native sendAudio Sender
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_tg_bot(event: AstrMessageEvent) -> Any:
        candidates: list[Any] = []
        for attr in ("client", "bot"):
            obj = getattr(event, attr, None)
            if obj is not None:
                candidates.append(obj)
                for nested in ("bot", "client"):
                    sub = getattr(obj, nested, None)
                    if sub is not None:
                        candidates.append(sub)

        for cand in candidates:
            if callable(getattr(cand, "send_audio", None)):
                return cand
        return None

    @staticmethod
    def _resolve_tg_chat_id(event: AstrMessageEvent) -> int | str:
        msg_obj = getattr(event, "message_obj", None)
        raw = getattr(msg_obj, "raw_message", None) if msg_obj is not None else None
        if raw is not None:
            chat = getattr(raw, "chat", None)
            if chat is not None and getattr(chat, "id", None) is not None:
                return chat.id
            eff_chat = getattr(raw, "effective_chat", None)
            if eff_chat is not None and getattr(eff_chat, "id", None) is not None:
                return eff_chat.id
            inner_msg = getattr(raw, "message", None)
            if inner_msg is not None:
                inner_chat = getattr(inner_msg, "chat", None)
                if inner_chat is not None and getattr(inner_chat, "id", None) is not None:
                    return inner_chat.id

        sender_id = str(event.get_sender_id() or "").strip()
        if sender_id.lstrip("-").isdigit():
            return int(sender_id)
        return sender_id

    async def _send_tg_audio(
        self, event: AstrMessageEvent, audio: AudioResult
    ) -> None:
        safe_ext = (audio.ext or "mp3").lower().lstrip(".")
        safe_filename = (
            f"{_sanitize_filename(audio.artist)} - {_sanitize_filename(audio.title)}.{safe_ext}"
        )
        caption = (
            "⚠️ 当前歌曲受版权/会员限制，仅为试听片段" if audio.is_trial else None
        )

        bot = self._resolve_tg_bot(event)
        chat_id = self._resolve_tg_chat_id(event)

        try:
            if bot is not None and chat_id:
                try:
                    send_action = getattr(bot, "send_chat_action", None)
                    if callable(send_action):
                        try:
                            await send_action(chat_id=chat_id, action="upload_audio")
                        except Exception as exc:
                            logger.debug(f"[kugou_lite] 推送 upload_audio 状态失败: {exc}")

                    thumb_bytes = (
                        await asyncio.to_thread(_read_bytes_sync, audio.thumb_path)
                        if audio.thumb_path and audio.thumb_path.exists()
                        else None
                    )

                    sig = inspect.signature(bot.send_audio)
                    params = sig.parameters
                    accepts_var_kw = any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                    )

                    with audio.audio_path.open("rb") as audio_fp:
                        kwargs: dict[str, Any] = {
                            "chat_id": chat_id,
                            "audio": audio_fp,
                            "filename": safe_filename,
                            "title": audio.title,
                            "performer": audio.artist,
                        }
                        if audio.duration > 0:
                            kwargs["duration"] = audio.duration
                        if caption:
                            kwargs["caption"] = caption
                        if thumb_bytes is not None:
                            if "thumbnail" in params or accepts_var_kw:
                                kwargs["thumbnail"] = thumb_bytes
                            elif "thumb" in params:
                                kwargs["thumb"] = thumb_bytes
                        if "read_timeout" in params or accepts_var_kw:
                            kwargs["read_timeout"] = 120
                        if "write_timeout" in params or accepts_var_kw:
                            kwargs["write_timeout"] = 120

                        await bot.send_audio(**kwargs)
                    return
                except Exception as exc:
                    err_lower = str(exc).lower()
                    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or any(
                        tok in err_lower for tok in ("timed out", "timeout")
                    ):
                        logger.warning(
                            f"[kugou_lite] 调用 Telegram 原生 send_audio 超时，跳过降级避免重复发送: {exc}"
                        )
                        raise _TgSendTimeoutError(
                            "Telegram 发送音频超时，请稍候确认聊天窗口是否已收到"
                        ) from exc
                    logger.warning(
                        f"[kugou_lite] 调用 Telegram 原生 send_audio 失败，降级使用 Comp.File 发送: {exc}"
                    )
            else:
                logger.warning(
                    "[kugou_lite] 未能获取 Telegram 原生 Bot 实例，降级使用 Comp.File 发送音频"
                )

            chain: list[Any] = [Comp.File(file=str(audio.audio_path), name=safe_filename)]
            if caption:
                chain.append(Comp.Plain(caption))
            await event.send(event.chain_result(chain))
        finally:
            if audio.ephemeral:
                try:
                    audio.audio_path.unlink(missing_ok=True)
                except OSError:
                    pass
                if audio.thumb_path is not None:
                    try:
                        audio.thumb_path.unlink(missing_ok=True)
                    except OSError:
                        pass

    # ------------------------------------------------------------------
    # Shared Music Actions
    # ------------------------------------------------------------------

    async def _action_play(self, event: AstrMessageEvent, query: str) -> str:
        clean_q = (query or "").strip()
        if not clean_q:
            return "请提供要播放的歌曲名或歌手名。"

        await self.store.ensure_fresh(self._cfg_int("playlist_sync_hours", 6))

        filter_noise = self._cfg_bool("filter_noise_versions", True)
        candidates, from_playlist = await self.store.search_two_tier(
            clean_q, filter_noise_versions=filter_noise
        )
        if not candidates:
            return f"未找到与“{clean_q}”相关的歌曲。"

        session_key = self._get_session_key(event)
        max_cache_mb = self._cfg_int("max_cache_mb", 500)
        preferred_quality = self._get_preferred_quality()
        embed_lyrics = self._cfg_bool("embed_lyrics", True)

        last_err: Exception | None = None
        tried_hashes: set[str] = set()

        async def _try_pool(
            pool: list[dict[str, Any]], is_playlist_pool: bool
        ) -> str | None:
            nonlocal last_err
            for idx, track in enumerate(pool[:5]):
                h = str(track.get("hash") or "").strip()
                if h:
                    tried_hashes.add(h)
                try:
                    audio = await self.audio_mgr.get_or_download(
                        track,
                        max_cache_mb=max_cache_mb,
                        preferred_quality=preferred_quality,
                        embed_lyrics=embed_lyrics,
                    )
                    await self._send_tg_audio(event, audio)
                    self.store.record_search(
                        session_key,
                        clean_q,
                        pool,
                        index=idx,
                        from_playlist=is_playlist_pool,
                    )
                    self.store.record_sent(session_key, h, track=track)
                    source_text = audio.source or "全网搜索"
                    trial_note = "（试听片段）" if audio.is_trial else ""
                    return f"已发送歌曲：《{audio.title} - {audio.artist}》（来源：{source_text}）{trial_note}"
                except (KugouAuthError, _TgSendTimeoutError):
                    raise
                except KugouApiError as exc:
                    last_err = exc
                    logger.debug(
                        f"[kugou_lite] 候选歌曲 {track.get('title')} 获取失败，尝试下一顺位: {exc}"
                    )
            return None

        sent_msg = await _try_pool(candidates, from_playlist)
        if sent_msg is not None:
            return sent_msg

        # Tier 1 playlist matches all failed: fall back automatically to Tier 2 global search
        if from_playlist:
            global_candidates = await self.store.search_global(
                clean_q,
                filter_noise_versions=filter_noise,
                exclude_hashes=tried_hashes,
            )
            if global_candidates:
                sent_msg = await _try_pool(global_candidates, False)
                if sent_msg is not None:
                    return sent_msg

        return f"歌曲获取失败：{last_err or '暂无可用音频资源'}"

    async def _action_random(
        self, event: AstrMessageEvent, playlist_name: str = ""
    ) -> str:
        await self.store.ensure_fresh(self._cfg_int("playlist_sync_hours", 6))

        enabled = self.store.get_enabled_playlists()
        if not enabled:
            return "当前没有开放给 Bot 的个人歌单，请先在 AstrBot WebUI 控制面板同步并勾选开放歌单。"

        session_key = self._get_session_key(event)
        max_cache_mb = self._cfg_int("max_cache_mb", 500)
        preferred_quality = self._get_preferred_quality()
        embed_lyrics = self._cfg_bool("embed_lyrics", True)

        tried_hashes: set[str] = set()
        last_err: Exception | None = None

        for attempt in range(5):
            track, chosen_pl = self.store.pick_random_track(
                session_key,
                playlist_name=playlist_name,
                exclude_hashes=tried_hashes,
            )
            if track is None:
                if attempt == 0:
                    if playlist_name.strip():
                        return f"未在已开放歌单中找到名为“{playlist_name.strip()}”的歌单，或该歌单暂无歌曲。"
                    return "已开放的歌单中暂无可播放歌曲。"
                break

            h = str(track.get("hash") or "").strip()
            if h:
                tried_hashes.add(h)

            try:
                audio = await self.audio_mgr.get_or_download(
                    track,
                    max_cache_mb=max_cache_mb,
                    preferred_quality=preferred_quality,
                    embed_lyrics=embed_lyrics,
                )
                await self._send_tg_audio(event, audio)
                search_hint = f"{track.get('title', '')} {track.get('artist', '')}".strip()
                self.store.record_search(
                    session_key,
                    search_hint,
                    [track],
                    index=0,
                    from_playlist=True,
                )
                self.store.record_sent(session_key, h, track=track)
                trial_note = "（试听片段）" if audio.is_trial else ""
                return f"已随机发送歌曲：《{audio.title} - {audio.artist}》（来源：个人歌单《{chosen_pl}》）{trial_note}"
            except (KugouAuthError, _TgSendTimeoutError):
                raise
            except KugouApiError as exc:
                last_err = exc
                logger.debug(
                    f"[kugou_lite] 随机歌曲《{track.get('title')}》获取失败，重抽下一首: {exc}"
                )
                continue

        return f"随机点歌失败：{last_err or '所选歌单内暂无可用音频资源'}"

    async def _action_switch_version(self, event: AstrMessageEvent) -> str:
        session_key = self._get_session_key(event)
        filter_noise = self._cfg_bool("filter_noise_versions", True)
        max_cache_mb = self._cfg_int("max_cache_mb", 500)
        preferred_quality = self._get_preferred_quality()
        embed_lyrics = self._cfg_bool("embed_lyrics", True)

        for _ in range(5):
            track = await self.store.get_next_candidate(
                session_key, filter_noise_versions=filter_noise
            )
            if track is None:
                return "没有更多可切换的候选版本了，请重新点歌。"
            try:
                audio = await self.audio_mgr.get_or_download(
                    track,
                    max_cache_mb=max_cache_mb,
                    preferred_quality=preferred_quality,
                    embed_lyrics=embed_lyrics,
                )
                await self._send_tg_audio(event, audio)
                self.store.record_sent(session_key, track.get("hash", ""), track=track)
                source_text = audio.source or "全网搜索"
                trial_note = "（试听片段）" if audio.is_trial else ""
                return f"已切换并发送：《{audio.title} - {audio.artist}》（来源：{source_text}）{trial_note}"
            except (KugouAuthError, _TgSendTimeoutError):
                raise
            except KugouApiError as exc:
                logger.debug(f"[kugou_lite] 切换候选失败，继续尝试下一首: {exc}")
                continue

        return "后续候选版本均无法获取音频，请更换关键词重新点歌。"

    async def _action_lyrics(self, event: AstrMessageEvent, query: str = "") -> str:
        clean_q = (query or "").strip()
        session_key = self._get_session_key(event)
        target_track: dict[str, Any] | None = None

        if clean_q:
            filter_noise = self._cfg_bool("filter_noise_versions", True)
            candidates, _ = await self.store.search_two_tier(
                clean_q, filter_noise_versions=filter_noise
            )
            if candidates:
                target_track = candidates[0]
        else:
            target_track = self.store.get_last_played_track(session_key)
            if target_track is None:
                return "请提供要查询歌词的歌曲名，或先点播一首歌后再查询歌词。"

        if target_track is None:
            return f"未找到与“{clean_q}”相关的歌曲。"

        lrc = await self.client.get_lyrics(
            song_hash=str(target_track.get("hash") or ""),
            title=str(target_track.get("title") or ""),
            artist=str(target_track.get("artist") or ""),
            duration_sec=int(target_track.get("duration") or 0),
        )
        if not lrc:
            return f"暂未找到《{target_track.get('title', clean_q)}》的歌词。"

        header = f"🎵 《{target_track.get('title', '未知歌曲')} - {target_track.get('artist', '未知歌手')}》歌词：\n\n"
        max_body = 3500
        body = lrc if len(lrc) <= max_body else lrc[:max_body].rstrip() + "\n...(歌词过长已截断)"
        return header + body

    async def _action_list_playlists(self) -> str:
        await self.store.ensure_fresh(self._cfg_int("playlist_sync_hours", 6))
        enabled = self.store.get_enabled_playlists()
        if not enabled:
            return "当前没有开放给 Bot 的个人歌单，请前往 WebUI 控制面板同步并勾选开放歌单。"
        lines = [
            f"- {pl.get('name', '未命名歌单')}（{pl.get('count') or len(pl.get('tracks') or [])} 首）"
            for pl in enabled
        ]
        return f"已开放歌单（共 {len(enabled)} 个）：\n" + "\n".join(lines)

    async def _action_get_songs(
        self, playlist_name: str = "", query: str = ""
    ) -> str:
        await self.store.ensure_fresh(self._cfg_int("playlist_sync_hours", 6))

        enabled = self.store.get_enabled_playlists()
        if not enabled:
            return "当前没有开放给 Bot 的个人歌单。"

        lines, total, resolved_name = self.store.get_songs_for_llm(
            playlist_name=playlist_name, query=query
        )
        if resolved_name is None:
            return f"未找到名为“{playlist_name}”的开放歌单。"
        if not lines:
            return f"歌单《{resolved_name}》中没有匹配的歌曲。"

        header = f"歌单《{resolved_name}》"
        if total > len(lines):
            header += f"（共 {total} 首，已随机抽取展示前 {len(lines)} 首）"
        else:
            header += f"（共 {total} 首）"
        return header + "：\n" + "\n".join(lines)

    async def _action_sync(self) -> str:
        summary = await self.store.sync_all(fetch_enabled_tracks=True)
        return (
            f"歌单同步完成：共拉取 {summary['total_playlists']} 个歌单，"
            f"其中已开放 {summary['enabled_count']} 个（共缓存 {summary['enabled_tracks']} 首歌曲）。"
        )

    # ------------------------------------------------------------------
    # Unified Single LLM Tool (Strict: NO @filter.permission_type here)
    # ------------------------------------------------------------------

    @filter.llm_tool(name="kugou_music")
    async def kugou_music(
        self,
        event: AstrMessageEvent,
        action: str,
        query: str = "",
        playlist_name: str = "",
    ) -> str:
        """酷狗概念版个人歌单与点歌工具（仅限 Telegram 私聊直接发送音频）。

        Args:
            action(string): 操作类型，必须为以下之一：play（按歌名/歌手搜歌并发送音频）、random（从开放歌单随机放一首歌）、list_playlists（列出已开放的个人歌单）、get_songs（查看指定开放歌单内的曲目列表，单次最多返回40首）、switch_version（换个版本/下一顺位候选）、lyrics（查询指定歌曲或最近播放歌曲的歌词）、sync（立即同步酷狗概念版歌单）。
            query(string): 歌曲关键词（用于 play 的搜歌关键词、lyrics 的查词关键词，或 get_songs 时的筛选关键词），可选。
            playlist_name(string): 开放歌单名称（用于 random 或 get_songs），可选。
        """
        if not self._is_tg_private(event):
            return "当前插件仅支持在 Telegram 私聊中使用。"
        if not self._is_allowed_user(event):
            return "权限不足：当前插件仅限管理员使用。"

        await self._remember_admin_umo(event)
        act = (action or "").strip().lower()
        try:
            if act == "play":
                return await self._action_play(event, query)
            if act == "random":
                return await self._action_random(event, playlist_name)
            if act == "list_playlists":
                return await self._action_list_playlists()
            if act == "get_songs":
                return await self._action_get_songs(playlist_name, query)
            if act == "switch_version":
                return await self._action_switch_version(event)
            if act == "lyrics":
                return await self._action_lyrics(event, query)
            if act == "sync":
                return await self._action_sync()
            return (
                f"不支持的操作类型 '{action}'，请使用 "
                "play / random / list_playlists / get_songs / switch_version / lyrics / sync。"
            )
        except KugouAuthError as exc:
            return str(exc)
        except KugouApiError as exc:
            return f"操作失败：{exc}"
        except Exception as exc:
            logger.exception(f"[kugou_lite] kugou_music 工具执行异常: {exc}")
            return f"处理音乐请求时发生内部错误：{exc}"

    # ------------------------------------------------------------------
    # Fallback Commands (Telegram Private Only, Silent Ignore Elsewhere)
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_command_arg(event: AstrMessageEvent, cmd_name: str) -> str:
        raw = str(getattr(event, "message_str", "") or "").strip()
        pattern = rf"^[/!！]?{re.escape(cmd_name)}(?:@[A-Za-z0-9_]+)?\s*"
        return re.sub(pattern, "", raw, count=1).strip()

    @filter.command("点歌")
    async def cmd_play(self, event: AstrMessageEvent, keyword: str = ""):
        if not self._is_tg_private(event):
            return
        if not self._is_allowed_user(event):
            yield event.plain_result("权限不足：当前插件仅限管理员使用。")
            return

        await self._remember_admin_umo(event)
        query = self._extract_command_arg(event, "点歌") or (keyword or "").strip()
        if not query:
            yield event.plain_result("用法：/点歌 <歌名或歌手>")
            return

        try:
            result = await self._action_play(event, query)
            if result.startswith("已发送歌曲"):
                event.stop_event()
                return
            yield event.plain_result(result)
        except (KugouAuthError, KugouApiError) as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:
            logger.exception(f"[kugou_lite] /点歌 执行异常: {exc}")
            yield event.plain_result(f"点歌失败：{exc}")

    @filter.command("歌单")
    async def cmd_playlist(self, event: AstrMessageEvent, playlist_name: str = ""):
        if not self._is_tg_private(event):
            return
        if not self._is_allowed_user(event):
            yield event.plain_result("权限不足：当前插件仅限管理员使用。")
            return

        await self._remember_admin_umo(event)
        arg = self._extract_command_arg(event, "歌单") or (playlist_name or "").strip()
        try:
            if not arg:
                yield event.plain_result(await self._action_list_playlists())
            else:
                yield event.plain_result(await self._action_get_songs(arg))
        except (KugouAuthError, KugouApiError) as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:
            logger.exception(f"[kugou_lite] /歌单 执行异常: {exc}")
            yield event.plain_result(f"查询歌单失败：{exc}")

    @filter.command("随机")
    async def cmd_random(self, event: AstrMessageEvent, playlist_name: str = ""):
        if not self._is_tg_private(event):
            return
        if not self._is_allowed_user(event):
            yield event.plain_result("权限不足：当前插件仅限管理员使用。")
            return

        await self._remember_admin_umo(event)
        arg = self._extract_command_arg(event, "随机") or (playlist_name or "").strip()
        try:
            result = await self._action_random(event, arg)
            if result.startswith("已随机发送歌曲"):
                event.stop_event()
                return
            yield event.plain_result(result)
        except (KugouAuthError, KugouApiError) as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:
            logger.exception(f"[kugou_lite] /随机 执行异常: {exc}")
            yield event.plain_result(f"随机点歌失败：{exc}")

    async def _handle_switch_cmd(self, event: AstrMessageEvent):
        if not self._is_tg_private(event):
            return
        if not self._is_allowed_user(event):
            yield event.plain_result("权限不足：当前插件仅限管理员使用。")
            return

        await self._remember_admin_umo(event)
        try:
            result = await self._action_switch_version(event)
            if result.startswith("已切换并发送"):
                event.stop_event()
                return
            yield event.plain_result(result)
        except (KugouAuthError, KugouApiError) as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:
            logger.exception(f"[kugou_lite] /换版本 执行异常: {exc}")
            yield event.plain_result(f"切换版本失败：{exc}")

    @filter.command("换版本")
    async def cmd_switch_version(self, event: AstrMessageEvent):
        async for res in self._handle_switch_cmd(event):
            yield res

    @filter.command("换一首")
    async def cmd_switch_another(self, event: AstrMessageEvent):
        async for res in self._handle_switch_cmd(event):
            yield res

    @filter.command("歌词")
    async def cmd_lyrics(self, event: AstrMessageEvent, keyword: str = ""):
        if not self._is_tg_private(event):
            return
        if not self._is_allowed_user(event):
            yield event.plain_result("权限不足：当前插件仅限管理员使用。")
            return

        await self._remember_admin_umo(event)
        arg = self._extract_command_arg(event, "歌词") or (keyword or "").strip()
        try:
            yield event.plain_result(await self._action_lyrics(event, arg))
        except (KugouAuthError, KugouApiError) as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:
            logger.exception(f"[kugou_lite] /歌词 执行异常: {exc}")
            yield event.plain_result(f"查询歌词失败：{exc}")

    @filter.command("签到")
    async def cmd_checkin(self, event: AstrMessageEvent):
        if not self._is_tg_private(event):
            return
        if not self._is_allowed_user(event):
            yield event.plain_result("权限不足：当前插件仅限管理员使用。")
            return

        await self._remember_admin_umo(event)
        try:
            res = await self.client.checkin_daily_vip(
                auto_upgrade=self._cfg_bool("auto_vip_upgrade", True),
                force=True,
                strategy=self._get_checkin_strategy(),
                jitter_minutes=self._get_jitter_minutes(),
            )
            if self._cfg_bool("auto_vip_checkin", True):
                self._next_checkin_dt = self._compute_next_checkin(
                    datetime.now(_CN_TZ), allow_catchup=False
                )
            vip = res.get("vip") or {}
            expire_info = (
                f"\nVIP 类型：{vip.get('vip_type') or '概念版 VIP'}（到期：{vip.get('expire_time') or '有效中'}）"
                if vip.get("is_vip")
                else "\n当前未开通 VIP"
            )
            yield event.plain_result(f"{res.get('message', '签到完成')}{expire_info}")
        except (KugouAuthError, KugouApiError) as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:
            logger.exception(f"[kugou_lite] /签到 执行异常: {exc}")
            yield event.plain_result(f"VIP 签到失败：{exc}")

    # ------------------------------------------------------------------
    # WebUI Panel Backend APIs
    # ------------------------------------------------------------------

    def _register_web_routes(self) -> None:
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/status",
            self.api_status,
            ["GET"],
            "Get KuGouMusicApi connectivity, account login status, and cache stats",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/auth/qrcode",
            self.api_auth_qrcode,
            ["POST"],
            "Create Kugou Lite QR code for login",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/auth/status",
            self.api_auth_status,
            ["GET"],
            "Stream QR code login status via SSE",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/auth/logout",
            self.api_auth_logout,
            ["POST"],
            "Clear local Kugou Lite login credentials and cached playlists",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/playlists",
            self.api_get_playlists,
            ["GET"],
            "List cached playlists and visibility toggles",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/playlists/tracks",
            self.api_get_playlist_tracks,
            ["GET"],
            "List cached tracks of a single playlist",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/playlists/sync",
            self.api_sync_playlists,
            ["POST"],
            "Force sync playlists from Kugou Lite",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/playlists/visibility",
            self.api_save_visibility,
            ["POST"],
            "Save enabled playlist IDs exposed to Bot",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/playlists/toggle",
            self.api_toggle_playlist,
            ["POST"],
            "Atomically toggle a single playlist visibility",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/playlists/toggle_all",
            self.api_toggle_all_playlists,
            ["POST"],
            "Enable or disable all cached playlists",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/cache/clear",
            self.api_clear_cache,
            ["POST"],
            "Clear local audio cache",
        )
        self.context.register_web_api(
            f"/{PLUGIN_NAME}/vip/checkin",
            self.api_vip_checkin,
            ["POST"],
            "Check VIP status and trigger daily VIP check-in",
        )

    async def api_status(self):
        user = self.client.get_public_user()
        vip = self.client.get_cached_vip()
        auth_expired = False

        if user["logged_in"]:
            started = time.monotonic()
            try:
                user = await self.client.get_user_detail()
                latency_ms = int((time.monotonic() - started) * 1000)
                health = {
                    "online": True,
                    "latency_ms": latency_ms,
                    "mode": "direct",
                    "api_base_url": "内置直连（酷狗概念版）",
                    "error": None,
                }
            except KugouAuthError:
                latency_ms = int((time.monotonic() - started) * 1000)
                auth_expired = True
                user = {"logged_in": False, "userid": "", "nickname": "", "avatar": ""}
                vip = {
                    "is_vip": False,
                    "vip_type": "未开通",
                    "expire_time": "",
                    "expire_timestamp": 0,
                    "checked_at": 0.0,
                    "last_checkin_date": "",
                    "last_checkin_at": 0.0,
                    "last_checkin_failed_at": 0.0,
                    "last_checkin_message": "",
                }
                health = {
                    "online": True,
                    "latency_ms": latency_ms,
                    "mode": "direct",
                    "api_base_url": "内置直连（酷狗概念版）",
                    "error": None,
                }
            except Exception as exc:
                logger.debug(f"[kugou_lite] status 刷新用户详情跳过: {exc}")
                health = await self.client.check_health()

            if user.get("logged_in") and health.get("online"):
                try:
                    vip = await self.client.get_vip_detail()
                except KugouAuthError:
                    auth_expired = True
                    user = {"logged_in": False, "userid": "", "nickname": "", "avatar": ""}
                    vip = {
                        "is_vip": False,
                        "vip_type": "未开通",
                        "expire_time": "",
                        "expire_timestamp": 0,
                        "checked_at": 0.0,
                        "last_checkin_date": "",
                        "last_checkin_at": 0.0,
                        "last_checkin_failed_at": 0.0,
                        "last_checkin_message": "",
                    }
                except Exception as exc:
                    logger.debug(f"[kugou_lite] status 刷新 VIP 状态跳过: {exc}")
        else:
            health = await self.client.check_health()

        cache = await self.audio_mgr.get_cache_stats(
            self._cfg_int("max_cache_mb", 500)
        )
        vip_schedule = self._build_vip_schedule_info()
        return json_response(
            {
                "api": health,
                "user": user,
                "auth_expired": auth_expired,
                "vip": vip,
                "vip_schedule": vip_schedule,
                "cache": cache,
                "last_sync_at": self.store.last_sync_at,
            }
        )

    async def api_vip_checkin(self):
        try:
            res = await self.client.checkin_daily_vip(
                auto_upgrade=self._cfg_bool("auto_vip_upgrade", True),
                force=True,
                strategy=self._get_checkin_strategy(),
                jitter_minutes=self._get_jitter_minutes(),
            )
            if self._cfg_bool("auto_vip_checkin", True):
                self._next_checkin_dt = self._compute_next_checkin(
                    datetime.now(_CN_TZ), allow_catchup=False
                )
            res["vip_schedule"] = self._build_vip_schedule_info()
            return json_response(res)
        except KugouAuthError as exc:
            return error_response(str(exc), status_code=401)
        except KugouApiError as exc:
            return error_response(str(exc), status_code=502)
        except Exception as exc:
            logger.exception(f"[kugou_lite] 手动 VIP 签到异常: {exc}")
            return error_response(f"VIP 签到失败: {exc}", status_code=500)

    async def api_auth_qrcode(self):
        try:
            qr = await self.client.create_qr()
            return json_response(qr)
        except KugouApiError as exc:
            return error_response(str(exc), status_code=502)
        except Exception as exc:
            logger.exception(f"[kugou_lite] 生成二维码异常: {exc}")
            return error_response(f"生成二维码失败: {exc}", status_code=500)

    async def api_auth_status(self):
        key = str(request.query.get("key") or "").strip()
        if not key:
            return error_response("缺少二维码 key 参数", status_code=400)

        if self._active_sse_count >= _MAX_SSE_STREAMS:
            return error_response("当前扫码监听连接过多，请稍后重试", status_code=429)

        self._active_sse_count += 1

        async def sse_stream():
            deadline = time.monotonic() + _SSE_TIMEOUT_SEC
            try:
                while time.monotonic() < deadline:
                    try:
                        status_data = await self.client.check_qr(key)
                    except KugouApiError as exc:
                        payload = {"status": "error", "message": str(exc)}
                        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                        return

                    if status_data.get("status") == "success":
                        if status_data.get("account_changed"):
                            await self.store.clear_all()
                        self._trigger_post_login_catchup()

                    yield f"data: {json.dumps(status_data, ensure_ascii=False)}\n\n"
                    if status_data.get("status") in ("success", "expired"):
                        return

                    await asyncio.sleep(_SSE_POLL_INTERVAL_SEC)

                timeout_payload = {
                    "status": "timeout",
                    "message": "扫码等待已超时（180秒），请刷新二维码重试",
                }
                yield f"data: {json.dumps(timeout_payload, ensure_ascii=False)}\n\n"
            except asyncio.CancelledError:
                logger.debug("[kugou_lite] SSE 客户端断开，停止二维码轮询")
                raise
            except GeneratorExit:
                return
            finally:
                self._active_sse_count = max(0, self._active_sse_count - 1)

        return stream_response(sse_stream(), content_type="text/event-stream")

    async def api_auth_logout(self):
        await self.client.clear_auth()
        await self.store.clear_all()
        return json_response({"logged_in": False})

    async def api_get_playlists(self):
        data = self.store.list_playlists_for_webui()
        return json_response(data)

    async def api_get_playlist_tracks(self):
        pid = str(request.query.get("id") or "").strip()
        if not pid:
            return error_response("缺少歌单 id 参数", status_code=400)
        detail = self.store.get_playlist_tracks_for_webui(pid)
        if detail is None:
            return error_response("未找到对应歌单，请先同步歌单", status_code=404)
        return json_response(detail)

    async def api_sync_playlists(self):
        try:
            summary = await self.store.sync_all(fetch_enabled_tracks=True)
            data = self.store.list_playlists_for_webui()
            data["summary"] = summary
            return json_response(data)
        except KugouAuthError as exc:
            return error_response(str(exc), status_code=401)
        except KugouApiError as exc:
            return error_response(str(exc), status_code=502)
        except Exception as exc:
            logger.exception(f"[kugou_lite] 同步歌单异常: {exc}")
            return error_response(f"同步歌单失败: {exc}", status_code=500)

    async def api_save_visibility(self):
        body = await request.json(default={})
        if not isinstance(body, dict):
            return error_response("请求体格式错误", status_code=400)

        enabled_ids = body.get("enabled_playlist_ids")
        if not isinstance(enabled_ids, list):
            return error_response("enabled_playlist_ids 必须为数组", status_code=400)

        try:
            result = await self.store.set_enabled_playlist_ids(
                [str(x) for x in enabled_ids]
            )
            data = self.store.list_playlists_for_webui()
            data.update(result)
            return json_response(data)
        except Exception as exc:
            logger.exception(f"[kugou_lite] 保存歌单可见性失败: {exc}")
            return error_response(f"保存歌单可见性失败: {exc}", status_code=500)

    async def api_toggle_playlist(self):
        body = await request.json(default={})
        if not isinstance(body, dict):
            return error_response("请求体格式错误", status_code=400)

        pid = str(body.get("playlist_id") or "").strip()
        if not pid:
            return error_response("缺少 playlist_id 参数", status_code=400)
        enabled = bool(body.get("enabled", False))

        try:
            data = await self.store.toggle_playlist(pid, enabled)
            return json_response(data)
        except KeyError as exc:
            return error_response(str(exc), status_code=404)
        except Exception as exc:
            logger.exception(f"[kugou_lite] 切换歌单状态失败: {exc}")
            return error_response(f"切换歌单状态失败: {exc}", status_code=500)

    async def api_toggle_all_playlists(self):
        body = await request.json(default={})
        if not isinstance(body, dict):
            return error_response("请求体格式错误", status_code=400)
        enabled = bool(body.get("enabled", False))

        try:
            data = await self.store.set_all_enabled(enabled)
            return json_response(data)
        except Exception as exc:
            logger.exception(f"[kugou_lite] 批量切换歌单失败: {exc}")
            return error_response(f"批量操作失败: {exc}", status_code=500)

    async def api_clear_cache(self):
        try:
            res = await self.audio_mgr.clear_cache()
            stats = await self.audio_mgr.get_cache_stats(
                self._cfg_int("max_cache_mb", 500)
            )
            return json_response({"cleared": res, "cache": stats})
        except Exception as exc:
            logger.exception(f"[kugou_lite] 清理音频缓存失败: {exc}")
            return error_response(f"清理缓存失败: {exc}", status_code=500)
