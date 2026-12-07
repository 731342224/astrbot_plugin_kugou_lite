from __future__ import annotations

import asyncio
import io
import os
import tempfile
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
from astrbot.api import logger
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1, USLT, ID3NoHeaderError
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from PIL import Image

from .kugou_client import KugouApiError, KugouClient

TG_MAX_BYTES = 48 * 1024 * 1024  # 48MB cap under Telegram 50MB Bot API limit
THUMB_MAX_DIM = 320
THUMB_MAX_BYTES = 200 * 1024
COVER_MAX_BYTES = 10 * 1024 * 1024
_AUDIO_EXTS = (".mp3", ".m4a", ".flac")
_QUALITY_ORDER = ("flac", "320", "128")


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
    ext: str = "mp3"
    ephemeral: bool = False
    quality: str = "320"


def _create_jpeg_thumbnail_sync(cover_bytes: bytes, thumb_path: Path) -> bool:
    tmp_name: str | None = None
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

            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=str(thumb_path.parent),
                prefix=f".{thumb_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_f:
                tmp_name = tmp_f.name
                tmp_f.write(encoded)
                tmp_f.flush()
            os.replace(tmp_name, thumb_path)
            tmp_name = None
            return True
    except Exception as exc:
        logger.debug(f"[kugou_lite] 封面缩略图压缩失败: {exc}")
        return False
    finally:
        if tmp_name:
            try:
                Path(tmp_name).unlink(missing_ok=True)
            except OSError:
                pass


def _sniff_audio_ext(path: Path, declared_ext: str = "mp3") -> str:
    try:
        with path.open("rb") as f:
            header = f.read(16)
    except OSError:
        header = b""

    if header.startswith(b"fLaC"):
        return "flac"
    if len(header) >= 8 and header[4:8] == b"ftyp":
        return "m4a"
    if header.startswith(b"ID3") or (
        len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0
    ):
        return "mp3"

    clean = (declared_ext or "mp3").lower().lstrip(".")
    if clean in ("mp3", "m4a", "flac"):
        return clean
    if clean in ("mp4", "aac"):
        return "m4a"
    return "mp3"


def _read_audio_duration_sync(audio_path: Path, ext: str = "mp3") -> int:
    try:
        resolved = _sniff_audio_ext(audio_path, ext)
        if resolved == "m4a":
            audio = MP4(str(audio_path))
        elif resolved == "flac":
            audio = FLAC(str(audio_path))
        else:
            audio = MP3(str(audio_path))
        if audio.info and getattr(audio.info, "length", 0):
            return max(0, int(round(audio.info.length)))
    except Exception:
        pass
    return 0


def _tag_and_probe_sync(
    part_path: Path,
    tmp_thumb_path: Path,
    cover_bytes: bytes | None,
    title: str,
    artist: str,
    album: str,
    lyrics_text: str,
    declared_ext: str,
    fallback_duration: int,
) -> tuple[int, bool, str]:
    has_thumb = False
    thumb_bytes: bytes | None = None
    if cover_bytes:
        has_thumb = _create_jpeg_thumbnail_sync(cover_bytes, tmp_thumb_path)
        if has_thumb and tmp_thumb_path.exists():
            thumb_bytes = tmp_thumb_path.read_bytes()

    resolved_ext = _sniff_audio_ext(part_path, declared_ext)
    safe_title = title or "未知歌曲"
    safe_artist = artist or "未知歌手"

    try:
        if resolved_ext == "m4a":
            mp4 = MP4(str(part_path))
            mp4["\xa9nam"] = [safe_title]
            mp4["\xa9ART"] = [safe_artist]
            if album:
                mp4["\xa9alb"] = [album]
            if lyrics_text:
                mp4["\xa9lyr"] = [lyrics_text]
            if thumb_bytes:
                mp4["covr"] = [MP4Cover(thumb_bytes, imageformat=MP4Cover.FORMAT_JPEG)]
            mp4.save()
        elif resolved_ext == "flac":
            flac = FLAC(str(part_path))
            flac["title"] = [safe_title]
            flac["artist"] = [safe_artist]
            if album:
                flac["album"] = [album]
            if lyrics_text:
                flac["lyrics"] = [lyrics_text]
            if thumb_bytes:
                flac.clear_pictures()
                pic = Picture()
                pic.type = 3
                pic.mime = "image/jpeg"
                pic.desc = "Cover"
                pic.data = thumb_bytes
                flac.add_picture(pic)
            flac.save()
        else:
            try:
                tags = ID3(str(part_path))
            except ID3NoHeaderError:
                tags = ID3()

            tags.delall("TIT2")
            tags.delall("TPE1")
            tags.delall("TALB")
            tags.delall("APIC")
            tags.delall("USLT")

            tags.add(TIT2(encoding=3, text=safe_title))
            tags.add(TPE1(encoding=3, text=safe_artist))
            if album:
                tags.add(TALB(encoding=3, text=album))
            if lyrics_text:
                tags.add(USLT(encoding=3, lang="chi", desc="", text=lyrics_text))
            if thumb_bytes:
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
        logger.warning(f"[kugou_lite] 写入音频标签失败 ({resolved_ext}): {exc}")

    actual_duration = _read_audio_duration_sync(part_path, resolved_ext)
    return actual_duration, has_thumb, resolved_ext


def _move_finalized_sync(
    part_path: Path,
    final_audio_path: Path,
    tmp_thumb_path: Path,
    final_thumb_path: Path | None,
) -> None:
    os.replace(part_path, final_audio_path)
    if final_thumb_path is not None and tmp_thumb_path.exists():
        os.replace(tmp_thumb_path, final_thumb_path)
    elif tmp_thumb_path.exists():
        tmp_thumb_path.unlink(missing_ok=True)


def _thumb_for_audio(audio_path: Path) -> Path:
    return audio_path.with_suffix(".thumb.jpg")


def _extract_key_stem(filename: str) -> str:
    stem = filename
    for suffix in (".thumb.jpg", ".mp3", ".m4a", ".flac"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    if ".trial." in stem:
        return stem.split(".trial.", 1)[0]
    for q_suffix in ("_flac", "_320", "_128"):
        if stem.endswith(q_suffix):
            return stem[: -len(q_suffix)]
    return stem


class AudioManager:
    """Downloads audio tracks, writes metadata tags + JPEG thumbnails, and maintains an LRU cache."""

    def __init__(self, data_dir: Path, client: KugouClient):
        self.cache_dir = Path(data_dir) / "cache" / "audio"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.client = client
        self._hash_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._active_keys: set[str] = set()

    def _get_lock(self, song_hash: str) -> asyncio.Lock:
        lock = self._hash_locks.get(song_hash)
        if lock is None:
            lock = asyncio.Lock()
            self._hash_locks[song_hash] = lock
        return lock

    @staticmethod
    def _is_valid_http_url(url: str) -> bool:
        return isinstance(url, str) and url.startswith(("http://", "https://"))

    async def _download_cover(self, cover_url: str) -> bytes | None:
        if not self._is_valid_http_url(cover_url):
            return None
        try:
            session = await self.client.get_session()
            timeout = aiohttp.ClientTimeout(total=10, connect=5)
            async with session.get(cover_url, timeout=timeout) as resp:
                if resp.status != 200:
                    return None
                content_len = resp.headers.get("Content-Length")
                if content_len and content_len.isdigit() and int(content_len) > COVER_MAX_BYTES:
                    return None
                buf = bytearray()
                async for chunk in resp.content.iter_chunked(32 * 1024):
                    if not chunk:
                        continue
                    if len(buf) + len(chunk) > COVER_MAX_BYTES:
                        return None
                    buf.extend(chunk)
                return bytes(buf) if buf else None
        except Exception as exc:
            logger.debug(f"[kugou_lite] 下载歌曲封面失败: {exc}")
        return None

    async def _stream_to_file(self, urls: list[str], dest_path: Path) -> int:
        session = await self.client.get_session()
        last_error: Exception | None = None

        for url in urls:
            if not self._is_valid_http_url(url):
                last_error = KugouApiError("音频链接协议无效")
                continue
            total_bytes = 0
            try:
                timeout = aiohttp.ClientTimeout(total=90, connect=10)
                async with session.get(url, timeout=timeout) as resp:
                    if resp.status >= 400:
                        last_error = KugouApiError(f"音频 CDN 返回 HTTP {resp.status}")
                        continue

                    ctype = str(resp.headers.get("Content-Type") or "").lower()
                    if ctype.startswith("text/") or any(
                        bad in ctype for bad in ("html", "json", "xml")
                    ):
                        last_error = KugouApiError(f"音频 CDN 返回非音频内容 ({ctype})")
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

        active_snapshot = set(self._active_keys)
        entries: list[tuple[float, int, Path]] = []
        total_size = 0
        for p in self.cache_dir.iterdir():
            if not p.is_file():
                continue
            name = p.name
            if name.endswith((".part", ".tmp")) or ".trial." in name:
                continue
            try:
                stat = p.stat()
            except OSError:
                continue
            total_size += stat.st_size
            if p.suffix.lower() in _AUDIO_EXTS:
                if _extract_key_stem(name) in active_snapshot:
                    continue
                entries.append((stat.st_mtime, stat.st_size, p))

        if total_size <= max_bytes:
            return

        entries.sort(key=lambda item: item[0])
        for _, size, audio_file in entries:
            if total_size <= max_bytes:
                break
            try:
                audio_file.unlink(missing_ok=True)
                total_size -= size
                thumb_path = _thumb_for_audio(audio_file)
                if thumb_path.exists():
                    thumb_size = thumb_path.stat().st_size
                    thumb_path.unlink(missing_ok=True)
                    total_size -= thumb_size
            except OSError as exc:
                logger.debug(f"[kugou_lite] LRU 清理缓存失败 ({audio_file.name}): {exc}")

    def _find_cached_audio_sync(
        self, safe_hash: str, preferred_quality: str
    ) -> tuple[Path, str, str] | None:
        start_idx = _QUALITY_ORDER.index(preferred_quality) if preferred_quality in _QUALITY_ORDER else 1
        qualities_to_check = _QUALITY_ORDER[start_idx:]
        for q in qualities_to_check:
            for ext_dot in _AUDIO_EXTS:
                cand = self.cache_dir / f"{safe_hash}_{q}{ext_dot}"
                if cand.exists() and cand.stat().st_size > 0:
                    return cand, ext_dot.lstrip("."), q

        if preferred_quality in ("320", "128"):
            legacy = self.cache_dir / f"{safe_hash}.mp3"
            if legacy.exists() and legacy.stat().st_size > 0:
                return legacy, "mp3", preferred_quality
        return None

    async def get_or_download(
        self,
        track: dict[str, Any],
        max_cache_mb: int = 500,
        preferred_quality: str = "320",
        embed_lyrics: bool = True,
    ) -> AudioResult:
        song_hash = str(track.get("hash") or "").strip()
        if not song_hash:
            raise KugouApiError("歌曲缺少有效 hash")

        safe_hash = "".join(ch for ch in song_hash if ch.isalnum() or ch in ("_", "-"))
        if not safe_hash:
            raise KugouApiError("歌曲 hash 格式非法")

        norm_quality = str(preferred_quality or "320").lower()
        if norm_quality not in _QUALITY_ORDER:
            norm_quality = "320"

        title = str(track.get("title") or "未知歌曲")
        artist = str(track.get("artist") or "未知歌手")
        album = str(track.get("album") or "")
        cover_url = str(track.get("cover_url") or "")
        expected_duration = int(track.get("duration") or 0)
        source = str(track.get("source") or "酷狗概念版")
        hq_hash = str(track.get("hq_hash") or "")
        sq_hash = str(track.get("sq_hash") or "")

        lock = self._get_lock(safe_hash)
        async with lock:
            self._active_keys.add(safe_hash)
            try:
                cached = await asyncio.to_thread(
                    self._find_cached_audio_sync, safe_hash, norm_quality
                )
                if cached is not None:
                    audio_path, cached_ext, cached_q = cached
                    actual_dur = (
                        await asyncio.to_thread(
                            _read_audio_duration_sync, audio_path, cached_ext
                        )
                        or expected_duration
                    )
                    is_cached_trial = expected_duration > 90 and 0 < actual_dur <= 65
                    if not is_cached_trial:
                        await asyncio.to_thread(os.utime, audio_path, None)
                        thumb_path = _thumb_for_audio(audio_path)
                        if not thumb_path.exists() and cover_url:
                            cover_bytes = await self._download_cover(cover_url)
                            if cover_bytes:
                                await asyncio.to_thread(
                                    _create_jpeg_thumbnail_sync, cover_bytes, thumb_path
                                )
                        return AudioResult(
                            audio_path=audio_path,
                            thumb_path=thumb_path if thumb_path.exists() else None,
                            title=title,
                            artist=artist,
                            album=album,
                            duration=actual_dur,
                            is_trial=False,
                            source=source,
                            song_hash=song_hash,
                            ext=cached_ext,
                            ephemeral=False,
                            quality=cached_q,
                        )
                    # Remove stale trial clip cached by older versions before re-downloading
                    await asyncio.to_thread(audio_path.unlink, missing_ok=True)
                    old_thumb = _thumb_for_audio(audio_path)
                    if old_thumb.exists():
                        await asyncio.to_thread(old_thumb.unlink, missing_ok=True)

                album_id = int(track.get("album_id") or 0)
                album_audio_id = int(track.get("album_audio_id") or 0)

                url_info = await self.client.get_song_url(
                    song_hash,
                    quality=norm_quality,
                    album_id=album_id,
                    album_audio_id=album_audio_id,
                    hq_hash=hq_hash,
                    sq_hash=sq_hash,
                )
                while (
                    url_info.get("file_size", 0) > TG_MAX_BYTES
                    and url_info.get("quality") in ("flac", "320")
                ):
                    next_q = "320" if url_info.get("quality") == "flac" else "128"
                    url_info = await self.client.get_song_url(
                        song_hash,
                        quality=next_q,
                        free_part=bool(url_info.get("is_trial")),
                        album_id=album_id,
                        album_audio_id=album_audio_id,
                        hq_hash=hq_hash,
                        sq_hash=sq_hash,
                    )

                uid_tag = f"{os.getpid()}.{id(lock)}"
                part_path = self.cache_dir / f"{safe_hash}.{uid_tag}.part"
                tmp_thumb_path = self.cache_dir / f"{safe_hash}.{uid_tag}.thumb.tmp"

                try:
                    cover_task = asyncio.create_task(self._download_cover(cover_url))
                    lyrics_task = (
                        asyncio.create_task(
                            self.client.get_lyrics(
                                song_hash=song_hash,
                                title=title,
                                artist=artist,
                                duration_sec=expected_duration or int(url_info.get("duration") or 0),
                            )
                        )
                        if embed_lyrics
                        else None
                    )

                    try:
                        try:
                            await self._stream_to_file(url_info["urls"], part_path)
                        except KugouApiError as exc:
                            if str(exc) == "AUDIO_TOO_LARGE" and url_info.get("quality") in ("flac", "320"):
                                downgraded = False
                                while url_info.get("quality") in ("flac", "320"):
                                    next_q = "320" if url_info.get("quality") == "flac" else "128"
                                    url_info = await self.client.get_song_url(
                                        song_hash,
                                        quality=next_q,
                                        free_part=bool(url_info.get("is_trial")),
                                        album_id=album_id,
                                        album_audio_id=album_audio_id,
                                        hq_hash=hq_hash,
                                        sq_hash=sq_hash,
                                    )
                                    try:
                                        await self._stream_to_file(url_info["urls"], part_path)
                                        downgraded = True
                                        break
                                    except KugouApiError as retry_exc:
                                        if str(retry_exc) == "AUDIO_TOO_LARGE":
                                            continue
                                        raise
                                if not downgraded:
                                    raise KugouApiError(
                                        "音频文件超过 48MB 限制，无法通过 Telegram 发送"
                                    ) from exc
                            elif str(exc) == "AUDIO_TOO_LARGE":
                                raise KugouApiError(
                                    "音频文件超过 48MB 限制，无法通过 Telegram 发送"
                                ) from exc
                            else:
                                raise
                    except BaseException:
                        for t in (cover_task, lyrics_task):
                            if t is not None and not t.done():
                                t.cancel()
                        await asyncio.gather(
                            *(t for t in (cover_task, lyrics_task) if t is not None),
                            return_exceptions=True,
                        )
                        raise

                    cover_bytes = await cover_task
                    lyrics_text = await lyrics_task if lyrics_task is not None else ""

                    fallback_dur = expected_duration or int(url_info.get("duration") or 0)
                    decoded_dur, has_thumb, resolved_ext = await asyncio.to_thread(
                        _tag_and_probe_sync,
                        part_path,
                        tmp_thumb_path,
                        cover_bytes,
                        title,
                        artist,
                        album,
                        lyrics_text,
                        str(url_info.get("ext") or "mp3"),
                        fallback_dur,
                    )

                    if expected_duration > 90 and decoded_dur > 0:
                        if decoded_dur <= 65:
                            is_trial = True
                        elif decoded_dur >= expected_duration - 15:
                            is_trial = False
                        else:
                            is_trial = bool(url_info.get("is_trial"))
                    else:
                        is_trial = bool(url_info.get("is_trial"))

                    actual_dur = decoded_dur or (
                        int(url_info.get("duration") or 0)
                        if is_trial
                        else max(0, int(fallback_dur or 0))
                    )

                    actual_q = str(url_info.get("quality") or norm_quality)
                    if is_trial:
                        final_audio = (
                            self.cache_dir
                            / f"{safe_hash}.trial.{uid_tag}.{resolved_ext}"
                        )
                        final_thumb = (
                            self.cache_dir
                            / f"{safe_hash}.trial.{uid_tag}.thumb.jpg"
                        )
                    else:
                        final_audio = (
                            self.cache_dir
                            / f"{safe_hash}_{actual_q}.{resolved_ext}"
                        )
                        final_thumb = _thumb_for_audio(final_audio)

                    await asyncio.to_thread(
                        _move_finalized_sync,
                        part_path,
                        final_audio,
                        tmp_thumb_path,
                        final_thumb if has_thumb else None,
                    )
                finally:
                    if part_path.exists():
                        part_path.unlink(missing_ok=True)
                    if tmp_thumb_path.exists():
                        tmp_thumb_path.unlink(missing_ok=True)

                if not is_trial:
                    await asyncio.to_thread(self._evict_lru_sync, max_cache_mb)

                return AudioResult(
                    audio_path=final_audio,
                    thumb_path=final_thumb if has_thumb and final_thumb.exists() else None,
                    title=title,
                    artist=artist,
                    album=album,
                    duration=actual_dur,
                    is_trial=is_trial,
                    source=source,
                    song_hash=song_hash,
                    ext=resolved_ext,
                    ephemeral=is_trial,
                    quality=actual_q,
                )
            finally:
                self._active_keys.discard(safe_hash)

    def _get_cache_stats_sync(self, max_cache_mb: int) -> dict[str, Any]:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        audio_count = 0
        total_bytes = 0
        for p in self.cache_dir.iterdir():
            if not p.is_file():
                continue
            name = p.name
            if name.endswith((".part", ".tmp")) or ".trial." in name:
                continue
            try:
                total_bytes += p.stat().st_size
                if p.suffix.lower() in _AUDIO_EXTS:
                    audio_count += 1
            except OSError:
                continue
        return {
            "file_count": audio_count,
            "total_bytes": total_bytes,
            "used_mb": round(total_bytes / (1024 * 1024), 2),
            "max_mb": max(10, int(max_cache_mb or 500)),
        }

    async def get_cache_stats(self, max_cache_mb: int = 500) -> dict[str, Any]:
        return await asyncio.to_thread(self._get_cache_stats_sync, max_cache_mb)

    def _clear_cache_sync(self) -> dict[str, Any]:
        if not self.cache_dir.exists():
            return {"deleted_files": 0, "freed_bytes": 0, "freed_mb": 0.0}
        active_snapshot = set(self._active_keys)
        deleted = 0
        freed = 0
        for p in self.cache_dir.iterdir():
            if not p.is_file():
                continue
            name = p.name
            if name.endswith((".part", ".tmp")) or ".trial." in name:
                continue
            if _extract_key_stem(name) in active_snapshot:
                continue
            try:
                size = p.stat().st_size
                p.unlink(missing_ok=True)
                if p.suffix.lower() in _AUDIO_EXTS:
                    deleted += 1
                freed += size
            except OSError as exc:
                logger.warning(f"[kugou_lite] 删除缓存文件失败 ({name}): {exc}")
        return {
            "deleted_files": deleted,
            "freed_bytes": freed,
            "freed_mb": round(freed / (1024 * 1024), 2),
        }

    async def clear_cache(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._clear_cache_sync)
