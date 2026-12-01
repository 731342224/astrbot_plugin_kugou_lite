from __future__ import annotations

import asyncio
import io
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
from astrbot.api import logger
from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1, ID3NoHeaderError
from mutagen.mp3 import MP3
from PIL import Image

from .kugou_client import KugouApiError, KugouClient

TG_MAX_BYTES = 48 * 1024 * 1024  # 48MB cap under Telegram 50MB Bot API limit
THUMB_MAX_DIM = 320
THUMB_MAX_BYTES = 200 * 1024


@dataclass
class AudioResult:
    audio_path: Path
    thumb_path: Path | None
    title: str
    artist: str
    album: str
    duration: int
    is_trial: bool
    source: str
    song_hash: str


def _create_jpeg_thumbnail_sync(cover_bytes: bytes, thumb_path: Path) -> bool:
    try:
        with Image.open(io.BytesIO(cover_bytes)) as img:
            if img.mode != "RGB":
                img = img.convert("RGB")
            img.thumbnail((THUMB_MAX_DIM, THUMB_MAX_DIM), Image.Resampling.LANCZOS)

            encoded = b""
            for quality in (85, 75, 65, 50, 40):
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=quality, optimize=True)
                encoded = buf.getvalue()
                if len(encoded) <= THUMB_MAX_BYTES:
                    break

            if not encoded:
                return False

            tmp_thumb = thumb_path.with_suffix(".thumb.tmp")
            tmp_thumb.write_bytes(encoded)
            os.replace(tmp_thumb, thumb_path)
            return True
    except Exception as exc:
        logger.debug(f"[kugou_lite] 封面缩略图压缩失败: {exc}")
        return False


def _read_mp3_duration_sync(audio_path: Path) -> int:
    try:
        audio = MP3(str(audio_path))
        if audio.info and getattr(audio.info, "length", 0):
            return max(0, int(round(audio.info.length)))
    except Exception:
        pass
    return 0


def _finalize_audio_sync(
    part_path: Path,
    audio_path: Path,
    thumb_path: Path,
    cover_bytes: bytes | None,
    title: str,
    artist: str,
    album: str,
    fallback_duration: int,
) -> tuple[int, bool]:
    has_thumb = False
    if cover_bytes:
        has_thumb = _create_jpeg_thumbnail_sync(cover_bytes, thumb_path)

    # Write standard ID3v2 tags onto the downloaded file before atomic move
    try:
        try:
            tags = ID3(str(part_path))
        except ID3NoHeaderError:
            tags = ID3()

        tags.delall("TIT2")
        tags.delall("TPE1")
        tags.delall("TALB")
        tags.delall("APIC")

        tags.add(TIT2(encoding=3, text=title or "未知歌曲"))
        tags.add(TPE1(encoding=3, text=artist or "未知歌手"))
        if album:
            tags.add(TALB(encoding=3, text=album))

        if has_thumb and thumb_path.exists():
            thumb_bytes = thumb_path.read_bytes()
            tags.add(
                APIC(
                    encoding=3,
                    mime="image/jpeg",
                    type=3,
                    desc="Cover",
                    data=thumb_bytes,
                )
            )
        tags.save(str(part_path), v2_version=3)
    except Exception as exc:
        logger.warning(f"[kugou_lite] 写入 ID3 标签失败 ({audio_path.name}): {exc}")

    os.replace(part_path, audio_path)
    actual_duration = _read_mp3_duration_sync(audio_path) or max(0, int(fallback_duration or 0))
    return actual_duration, has_thumb


class AudioManager:
    """Downloads audio tracks, writes ID3v2 + JPEG thumbnails, and maintains an LRU MP3 cache."""

    def __init__(self, data_dir: Path, client: KugouClient):
        self.cache_dir = Path(data_dir) / "cache" / "audio"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.client = client
        self._hash_locks: dict[str, asyncio.Lock] = {}

    def _get_lock(self, song_hash: str) -> asyncio.Lock:
        lock = self._hash_locks.get(song_hash)
        if lock is None:
            lock = asyncio.Lock()
            self._hash_locks[song_hash] = lock
        return lock

    async def _download_cover(self, cover_url: str) -> bytes | None:
        if not cover_url:
            return None
        try:
            session = await self.client.get_session()
            timeout = aiohttp.ClientTimeout(total=10)
            async with session.get(cover_url, timeout=timeout) as resp:
                if resp.status == 200:
                    data = await resp.read()
                    if data and len(data) <= 10 * 1024 * 1024:
                        return data
        except Exception as exc:
            logger.debug(f"[kugou_lite] 下载歌曲封面失败: {exc}")
        return None

    async def _stream_to_file(self, urls: list[str], dest_path: Path) -> int:
        session = await self.client.get_session()
        last_error: Exception | None = None

        for url in urls:
            total_bytes = 0
            try:
                timeout = aiohttp.ClientTimeout(total=90, connect=10)
                async with session.get(url, timeout=timeout) as resp:
                    if resp.status >= 400:
                        last_error = KugouApiError(f"音频 CDN 返回 HTTP {resp.status}")
                        continue

                    content_len = resp.headers.get("Content-Length")
                    if content_len and content_len.isdigit() and int(content_len) > TG_MAX_BYTES:
                        raise KugouApiError("AUDIO_TOO_LARGE")

                    with dest_path.open("wb") as f:
                        async for chunk in resp.content.iter_chunked(64 * 1024):
                            if not chunk:
                                continue
                            total_bytes += len(chunk)
                            if total_bytes > TG_MAX_BYTES:
                                raise KugouApiError("AUDIO_TOO_LARGE")
                            f.write(chunk)

                    if total_bytes > 0:
                        return total_bytes
            except KugouApiError as exc:
                if dest_path.exists():
                    dest_path.unlink(missing_ok=True)
                if str(exc) == "AUDIO_TOO_LARGE":
                    raise
                last_error = exc
            except Exception as exc:
                if dest_path.exists():
                    dest_path.unlink(missing_ok=True)
                last_error = exc

        raise KugouApiError(f"下载音频文件失败: {last_error or '无可用下载链接'}")

    def _evict_lru_sync(self, max_cache_mb: int) -> None:
        max_bytes = max(10, int(max_cache_mb or 500)) * 1024 * 1024
        if not self.cache_dir.exists():
            return

        entries: list[tuple[float, int, Path]] = []
        total_size = 0
        for p in self.cache_dir.iterdir():
            if not p.is_file():
                continue
            try:
                stat = p.stat()
            except OSError:
                continue
            total_size += stat.st_size
            if p.suffix.lower() == ".mp3":
                entries.append((stat.st_mtime, stat.st_size, p))

        if total_size <= max_bytes:
            return

        entries.sort(key=lambda item: item[0])
        for _, size, mp3_path in entries:
            if total_size <= max_bytes:
                break
            try:
                mp3_path.unlink(missing_ok=True)
                total_size -= size
                thumb_path = mp3_path.with_suffix(".thumb.jpg")
                if thumb_path.exists():
                    thumb_size = thumb_path.stat().st_size
                    thumb_path.unlink(missing_ok=True)
                    total_size -= thumb_size
            except OSError as exc:
                logger.debug(f"[kugou_lite] LRU 清理缓存失败 ({mp3_path.name}): {exc}")

    async def get_or_download(
        self, track: dict[str, Any], max_cache_mb: int = 500
    ) -> AudioResult:
        song_hash = str(track.get("hash") or "").strip()
        if not song_hash:
            raise KugouApiError("歌曲缺少有效 hash")

        safe_hash = "".join(ch for ch in song_hash if ch.isalnum() or ch in ("_", "-"))
        if not safe_hash:
            raise KugouApiError("歌曲 hash 格式非法")

        title = str(track.get("title") or "未知歌曲")
        artist = str(track.get("artist") or "未知歌手")
        album = str(track.get("album") or "")
        cover_url = str(track.get("cover_url") or "")
        expected_duration = int(track.get("duration") or 0)
        source = str(track.get("source") or "酷狗概念版")

        audio_path = self.cache_dir / f"{safe_hash}.mp3"
        thumb_path = self.cache_dir / f"{safe_hash}.thumb.jpg"

        lock = self._get_lock(safe_hash)
        async with lock:
            if audio_path.exists() and audio_path.stat().st_size > 0:
                await asyncio.to_thread(os.utime, audio_path, None)
                if not thumb_path.exists() and cover_url:
                    cover_bytes = await self._download_cover(cover_url)
                    if cover_bytes:
                        await asyncio.to_thread(
                            _create_jpeg_thumbnail_sync, cover_bytes, thumb_path
                        )
                actual_dur = (
                    await asyncio.to_thread(_read_mp3_duration_sync, audio_path)
                    or expected_duration
                )
                is_trial = expected_duration > 90 and 0 < actual_dur <= 65
                return AudioResult(
                    audio_path=audio_path,
                    thumb_path=thumb_path if thumb_path.exists() else None,
                    title=title,
                    artist=artist,
                    album=album,
                    duration=actual_dur,
                    is_trial=is_trial,
                    source=source,
                    song_hash=song_hash,
                )

            album_id = int(track.get("album_id") or 0)
            album_audio_id = int(track.get("album_audio_id") or 0)

            url_info = await self.client.get_song_url(
                song_hash,
                quality="320",
                album_id=album_id,
                album_audio_id=album_audio_id,
            )
            if url_info.get("file_size", 0) > TG_MAX_BYTES:
                url_info = await self.client.get_song_url(
                    song_hash,
                    quality="128",
                    free_part=bool(url_info.get("is_trial")),
                    album_id=album_id,
                    album_audio_id=album_audio_id,
                )

            part_path = self.cache_dir / f"{safe_hash}.mp3.part"
            try:
                try:
                    await self._stream_to_file(url_info["urls"], part_path)
                except KugouApiError as exc:
                    if str(exc) == "AUDIO_TOO_LARGE" and url_info.get("quality") != "128":
                        url_info = await self.client.get_song_url(
                            song_hash,
                            quality="128",
                            free_part=bool(url_info.get("is_trial")),
                            album_id=album_id,
                            album_audio_id=album_audio_id,
                        )
                        try:
                            await self._stream_to_file(url_info["urls"], part_path)
                        except KugouApiError as retry_exc:
                            if str(retry_exc) == "AUDIO_TOO_LARGE":
                                raise KugouApiError(
                                    "音频文件超过 48MB 限制，无法通过 Telegram 发送"
                                ) from retry_exc
                            raise
                    elif str(exc) == "AUDIO_TOO_LARGE":
                        raise KugouApiError(
                            "音频文件超过 48MB 限制，无法通过 Telegram 发送"
                        ) from exc
                    else:
                        raise

                cover_bytes = await self._download_cover(cover_url)
                fallback_dur = expected_duration or int(url_info.get("duration") or 0)
                actual_dur, has_thumb = await asyncio.to_thread(
                    _finalize_audio_sync,
                    part_path,
                    audio_path,
                    thumb_path,
                    cover_bytes,
                    title,
                    artist,
                    album,
                    fallback_dur,
                )
            finally:
                if part_path.exists():
                    part_path.unlink(missing_ok=True)

            await asyncio.to_thread(self._evict_lru_sync, max_cache_mb)

            is_trial = bool(url_info.get("is_trial")) or (
                expected_duration > 90 and 0 < actual_dur <= 65
            )
            return AudioResult(
                audio_path=audio_path,
                thumb_path=thumb_path if has_thumb and thumb_path.exists() else None,
                title=title,
                artist=artist,
                album=album,
                duration=actual_dur,
                is_trial=is_trial,
                source=source,
                song_hash=song_hash,
            )

    def _get_cache_stats_sync(self, max_cache_mb: int) -> dict[str, Any]:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        mp3_count = 0
        total_bytes = 0
        for p in self.cache_dir.iterdir():
            if not p.is_file():
                continue
            try:
                total_bytes += p.stat().st_size
                if p.suffix.lower() == ".mp3":
                    mp3_count += 1
            except OSError:
                continue
        return {
            "file_count": mp3_count,
            "total_bytes": total_bytes,
            "used_mb": round(total_bytes / (1024 * 1024), 2),
            "max_mb": max(10, int(max_cache_mb or 500)),
        }

    async def get_cache_stats(self, max_cache_mb: int = 500) -> dict[str, Any]:
        return await asyncio.to_thread(self._get_cache_stats_sync, max_cache_mb)

    def _clear_cache_sync(self) -> dict[str, Any]:
        if not self.cache_dir.exists():
            return {"deleted_files": 0, "freed_bytes": 0}
        deleted = 0
        freed = 0
        for p in self.cache_dir.iterdir():
            if not p.is_file():
                continue
            try:
                size = p.stat().st_size
                p.unlink(missing_ok=True)
                if p.suffix.lower() == ".mp3":
                    deleted += 1
                freed += size
            except OSError as exc:
                logger.warning(f"[kugou_lite] 删除缓存文件失败 ({p.name}): {exc}")
        return {
            "deleted_files": deleted,
            "freed_bytes": freed,
            "freed_mb": round(freed / (1024 * 1024), 2),
        }

    async def clear_cache(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._clear_cache_sync)
