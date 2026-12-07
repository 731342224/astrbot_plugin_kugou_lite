from __future__ import annotations

import asyncio
import random
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .kugou_client import KugouClient, _atomic_write_json, _read_json_sync

_BRACKET_SUFFIX_RE = re.compile(r"[\(\[（【][^)\]）】]*[\)\]）】]")
_NOISE_EN_PATTERNS = {
    kw: re.compile(rf"(?<![A-Za-z0-9]){re.escape(kw)}(?![A-Za-z0-9])", re.IGNORECASE)
    for kw in ("dj", "live", "cover", "instrumental", "karaoke")
}
_NOISE_ZH_KEYWORDS = ("伴奏", "翻唱", "现场")
_MAX_SESSIONS = 100
_RECENT_HISTORY_LEN = 20
_MAX_LLM_SONGS = 40


def _normalize_text(text: str) -> str:
    cleaned = _BRACKET_SUFFIX_RE.sub("", (text or "").lower())
    cleaned = re.sub(r"[\s\-_/\\·•.,!?，。！？]+", "", cleaned)
    return cleaned.strip()


@dataclass
class _SessionState:
    candidates: list[dict[str, Any]] = field(default_factory=list)
    index: int = 0
    last_query: str = ""
    from_playlist: bool = False
    last_track: dict[str, Any] | None = None
    recent_hashes: deque[str] = field(
        default_factory=lambda: deque(maxlen=_RECENT_HISTORY_LEN)
    )


class PlaylistStore:
    """Manages local playlist cache, visibility toggles, two-tier search, and session deduplication."""

    def __init__(self, data_dir: Path, client: KugouClient):
        self.data_dir = Path(data_dir)
        self.store_path = self.data_dir / "playlists.json"
        self.client = client

        self._sync_lock = asyncio.Lock()
        self._last_sync_at: float = 0.0
        self._enabled_playlist_ids: list[str] = []
        self._playlists: dict[str, dict[str, Any]] = {}
        self._sessions: OrderedDict[str, _SessionState] = OrderedDict()

        self._load_sync()

    def _load_sync(self) -> None:
        try:
            data = _read_json_sync(self.store_path)
            self._last_sync_at = float(data.get("last_sync_at") or 0.0)
            enabled = data.get("enabled_playlist_ids") or []
            self._enabled_playlist_ids = [
                str(pid) for pid in enabled if isinstance(pid, (str, int)) and str(pid)
            ]
            raw_playlists = data.get("playlists") or {}
            if isinstance(raw_playlists, dict):
                self._playlists = {
                    str(pid): pl
                    for pid, pl in raw_playlists.items()
                    if isinstance(pl, dict) and str(pid)
                }
            elif isinstance(raw_playlists, list):
                self._playlists = {
                    str(pl["id"]): pl
                    for pl in raw_playlists
                    if isinstance(pl, dict) and pl.get("id")
                }
        except Exception as exc:
            logger.warning(f"[kugou_lite] 读取 playlists.json 失败，已初始化为空: {exc}")
            self._last_sync_at = 0.0
            self._enabled_playlist_ids = []
            self._playlists = {}

    async def _save(self) -> None:
        payload = {
            "last_sync_at": self._last_sync_at,
            "enabled_playlist_ids": list(self._enabled_playlist_ids),
            "playlists": self._playlists,
        }
        await asyncio.to_thread(_atomic_write_json, self.store_path, payload)

    async def clear_all(self) -> None:
        async with self._sync_lock:
            self._last_sync_at = 0.0
            self._enabled_playlist_ids = []
            self._playlists = {}
            self._sessions.clear()
            await self._save()

    @property
    def last_sync_at(self) -> float:
        return self._last_sync_at

    def is_stale(self, sync_hours: int) -> bool:
        hours = max(1, int(sync_hours or 6))
        if self._last_sync_at <= 0:
            return True
        return (time.time() - self._last_sync_at) >= hours * 3600

    async def ensure_fresh(self, sync_hours: int) -> None:
        if not self.client.has_auth():
            return
        if not self.is_stale(sync_hours):
            return
        async with self._sync_lock:
            if not self.is_stale(sync_hours):
                return
            try:
                await self._sync_locked(fetch_enabled_tracks=True)
            except Exception as exc:
                logger.warning(f"[kugou_lite] 后台静默同步歌单失败: {exc}")

    async def sync_all(self, fetch_enabled_tracks: bool = True) -> dict[str, Any]:
        async with self._sync_lock:
            return await self._sync_locked(fetch_enabled_tracks=fetch_enabled_tracks)

    async def _fetch_tracks_concurrent(
        self, pids: list[str], concurrency: int = 3
    ) -> dict[str, list[dict[str, Any]]]:
        if not pids:
            return {}
        sem = asyncio.Semaphore(max(1, concurrency))

        async def _worker(pid: str) -> tuple[str, list[dict[str, Any]] | None]:
            async with sem:
                try:
                    tracks = await self.client.get_playlist_tracks(pid)
                    return pid, tracks
                except Exception as exc:
                    pl_name = self._playlists.get(pid, {}).get("name", pid)
                    logger.warning(
                        f"[kugou_lite] 同步歌单《{pl_name}》曲目失败，保留旧缓存: {exc}"
                    )
                    return pid, None

        results = await asyncio.gather(*(_worker(pid) for pid in pids))
        return {pid: tracks for pid, tracks in results if tracks is not None}

    async def _sync_locked(self, fetch_enabled_tracks: bool = True) -> dict[str, Any]:
        remote_playlists = await self.client.get_user_playlists()
        enabled_set = set(self._enabled_playlist_ids)
        target_pids = [
            str(pl["id"])
            for pl in remote_playlists
            if fetch_enabled_tracks and str(pl["id"]) in enabled_set
        ]
        fetched_map = await self._fetch_tracks_concurrent(target_pids, concurrency=3)
        new_playlists: dict[str, dict[str, Any]] = {}

        for pl in remote_playlists:
            pid = str(pl["id"])
            prev = self._playlists.get(pid, {})
            cached_tracks = (
                fetched_map[pid]
                if pid in fetched_map
                else (prev.get("tracks") if isinstance(prev.get("tracks"), list) else [])
            )

            new_playlists[pid] = {
                "id": pid,
                "listid": pl.get("listid", ""),
                "name": pl["name"],
                "count": pl.get("count") or len(cached_tracks),
                "cover_url": pl.get("cover_url", ""),
                "source_type": pl.get("source_type", "自建"),
                "tracks": cached_tracks,
            }

        self._playlists = new_playlists
        self._enabled_playlist_ids = [
            pid for pid in self._enabled_playlist_ids if pid in new_playlists
        ]
        self._last_sync_at = time.time()
        await self._save()

        enabled_pls = self.get_enabled_playlists()
        total_tracks = sum(len(pl.get("tracks") or []) for pl in enabled_pls)
        return {
            "total_playlists": len(self._playlists),
            "enabled_count": len(enabled_pls),
            "enabled_tracks": total_tracks,
            "last_sync_at": self._last_sync_at,
        }

    async def set_enabled_playlist_ids(self, ids: list[str]) -> dict[str, Any]:
        async with self._sync_lock:
            valid_ids: list[str] = []
            seen: set[str] = set()
            for raw_id in ids:
                pid = str(raw_id).strip()
                if pid and pid in self._playlists and pid not in seen:
                    seen.add(pid)
                    valid_ids.append(pid)

            self._enabled_playlist_ids = valid_ids

            missing_pids = [
                pid for pid in valid_ids if not self._playlists[pid].get("tracks")
            ]
            fetched_map = await self._fetch_tracks_concurrent(missing_pids, concurrency=3)
            for pid, tracks in fetched_map.items():
                pl = self._playlists[pid]
                pl["tracks"] = tracks
                if tracks:
                    pl["count"] = len(tracks)

            await self._save()
            return {
                "enabled_playlist_ids": list(self._enabled_playlist_ids),
                "enabled_count": len(self._enabled_playlist_ids),
            }

    async def toggle_playlist(self, playlist_id: str, enabled: bool) -> dict[str, Any]:
        pid = str(playlist_id or "").strip()
        async with self._sync_lock:
            if pid not in self._playlists:
                raise KeyError(f"歌单不存在: {pid}")

            if enabled:
                if pid not in self._enabled_playlist_ids:
                    self._enabled_playlist_ids.append(pid)
                pl = self._playlists[pid]
                if not pl.get("tracks"):
                    fetched = await self._fetch_tracks_concurrent([pid], concurrency=1)
                    if pid in fetched:
                        pl["tracks"] = fetched[pid]
                        if fetched[pid]:
                            pl["count"] = len(fetched[pid])
            else:
                self._enabled_playlist_ids = [
                    x for x in self._enabled_playlist_ids if x != pid
                ]

            await self._save()
            data = self.list_playlists_for_webui()
            data["enabled_count"] = len(self._enabled_playlist_ids)
            return data

    async def set_all_enabled(self, enabled: bool) -> dict[str, Any]:
        async with self._sync_lock:
            if enabled:
                self._enabled_playlist_ids = list(self._playlists.keys())
                missing_pids = [
                    pid
                    for pid in self._enabled_playlist_ids
                    if not self._playlists[pid].get("tracks")
                ]
                fetched_map = await self._fetch_tracks_concurrent(
                    missing_pids, concurrency=3
                )
                for pid, tracks in fetched_map.items():
                    pl = self._playlists[pid]
                    pl["tracks"] = tracks
                    if tracks:
                        pl["count"] = len(tracks)
            else:
                self._enabled_playlist_ids = []

            await self._save()
            data = self.list_playlists_for_webui()
            data["enabled_count"] = len(self._enabled_playlist_ids)
            return data

    def get_playlist_tracks_for_webui(
        self, playlist_id: str, limit: int = 200
    ) -> dict[str, Any] | None:
        pid = str(playlist_id or "").strip()
        pl = self._playlists.get(pid)
        if not isinstance(pl, dict):
            return None
        raw_tracks = pl.get("tracks") or []
        enabled_set = set(self._enabled_playlist_ids)
        tracks_out = [
            {
                "hash": t.get("hash", ""),
                "title": t.get("title", "未知歌曲"),
                "artist": t.get("artist", "未知歌手"),
                "album": t.get("album", ""),
                "duration": int(t.get("duration") or 0),
                "cover_url": t.get("cover_url", ""),
            }
            for t in raw_tracks[: max(1, int(limit))]
        ]
        return {
            "id": pid,
            "name": pl.get("name", ""),
            "count": pl.get("count") or len(raw_tracks),
            "cached_tracks": len(raw_tracks),
            "enabled": pid in enabled_set,
            "source_type": pl.get("source_type", "自建"),
            "tracks": tracks_out,
        }

    def list_playlists_for_webui(self) -> dict[str, Any]:
        enabled_set = set(self._enabled_playlist_ids)
        items = []
        for pid, pl in self._playlists.items():
            tracks = pl.get("tracks") or []
            items.append(
                {
                    "id": pid,
                    "name": pl.get("name", ""),
                    "count": pl.get("count") or len(tracks),
                    "cached_tracks": len(tracks),
                    "cover_url": pl.get("cover_url", ""),
                    "source_type": pl.get("source_type", "自建"),
                    "enabled": pid in enabled_set,
                }
            )
        return {
            "last_sync_at": self._last_sync_at,
            "enabled_playlist_ids": list(self._enabled_playlist_ids),
            "playlists": items,
        }

    def get_enabled_playlists(self) -> list[dict[str, Any]]:
        enabled_set = set(self._enabled_playlist_ids)
        return [
            pl for pid, pl in self._playlists.items() if pid in enabled_set
        ]

    def _match_enabled_playlist(self, playlist_name: str) -> dict[str, Any] | None:
        enabled = self.get_enabled_playlists()
        if not enabled or not playlist_name:
            return None
        target = playlist_name.strip().lower()
        for pl in enabled:
            if pl.get("name", "").strip().lower() == target:
                return pl
        for pl in enabled:
            if target in pl.get("name", "").strip().lower():
                return pl
        return None

    def get_songs_for_llm(
        self, playlist_name: str = "", query: str = ""
    ) -> tuple[list[str], int, str | None]:
        """Returns (formatted_lines[:40], total_matched, matched_playlist_name)."""
        enabled = self.get_enabled_playlists()
        if not enabled:
            return [], 0, None

        matched_pl: dict[str, Any] | None = None
        if playlist_name.strip():
            matched_pl = self._match_enabled_playlist(playlist_name)
            if matched_pl is None:
                return [], 0, None
            pool = list(matched_pl.get("tracks") or [])
            resolved_name = matched_pl.get("name", "")
        else:
            pool = []
            seen_hashes: set[str] = set()
            for pl in enabled:
                for t in pl.get("tracks") or []:
                    h = t.get("hash")
                    if h and h not in seen_hashes:
                        seen_hashes.add(h)
                        pool.append(t)
            resolved_name = "全部开放歌单"

        q = (query or "").strip().lower()
        if q:
            q_norm = _normalize_text(q)
            filtered = []
            for t in pool:
                title = t.get("title", "")
                artist = t.get("artist", "")
                if (
                    q in title.lower()
                    or q in artist.lower()
                    or (q_norm and (q_norm in _normalize_text(title) or q_norm in _normalize_text(artist)))
                ):
                    filtered.append(t)
            pool = filtered

        total = len(pool)
        if total == 0:
            return [], 0, resolved_name

        selected = (
            random.sample(pool, _MAX_LLM_SONGS)
            if total > _MAX_LLM_SONGS
            else pool
        )
        lines = [f"{t.get('title', '未知歌曲')} - {t.get('artist', '未知歌手')}" for t in selected]
        return lines, total, resolved_name

    @staticmethod
    def _filter_noise(tracks: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
        q_raw = query or ""
        q_lower = q_raw.lower()
        active_zh = [kw for kw in _NOISE_ZH_KEYWORDS if kw not in q_lower]
        active_en = [
            pat
            for kw, pat in _NOISE_EN_PATTERNS.items()
            if not pat.search(q_raw)
        ]
        if not active_zh and not active_en:
            return tracks

        filtered: list[dict[str, Any]] = []
        for t in tracks:
            haystack = f"{t.get('title', '')} {t.get('album', '')}"
            haystack_lower = haystack.lower()
            if any(kw in haystack_lower for kw in active_zh):
                continue
            if any(pat.search(haystack) for pat in active_en):
                continue
            filtered.append(t)
        return filtered or tracks

    async def search_global(
        self,
        query: str,
        filter_noise_versions: bool = True,
        exclude_hashes: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        raw_q = (query or "").strip()
        if not raw_q:
            return []
        remote_tracks = await self.client.search_songs(raw_q, page=1, pagesize=25)
        if filter_noise_versions and remote_tracks:
            remote_tracks = self._filter_noise(remote_tracks, raw_q)
        if exclude_hashes:
            remote_tracks = [
                t for t in remote_tracks if t.get("hash") not in exclude_hashes
            ]
        return remote_tracks

    async def search_two_tier(
        self, query: str, filter_noise_versions: bool = True
    ) -> tuple[list[dict[str, Any]], bool]:
        """Tier 1: enabled playlists fuzzy match. Tier 2: global KuGou search."""
        raw_q = (query or "").strip()
        if not raw_q:
            return [], False

        q_lower = raw_q.lower()
        q_norm = _normalize_text(raw_q)
        tokens = [tok for tok in re.split(r"[\s\-_/]+", q_lower) if tok]

        scored: list[tuple[int, dict[str, Any]]] = []
        seen_hashes: set[str] = set()
        for pl in self.get_enabled_playlists():
            pl_name = pl.get("name", "")
            for t in pl.get("tracks") or []:
                h = t.get("hash", "")
                if not h or h in seen_hashes:
                    continue
                title = t.get("title", "")
                artist = t.get("artist", "")
                title_norm = _normalize_text(title)
                artist_norm = _normalize_text(artist)
                combined_lower = f"{title} {artist}".lower()

                score = 0
                if q_norm and title_norm == q_norm:
                    score = 100
                elif q_norm and (
                    q_norm == f"{title_norm}{artist_norm}"
                    or q_norm == f"{artist_norm}{title_norm}"
                ):
                    score = 95
                elif q_norm and q_norm in title_norm:
                    score = 80
                elif q_lower in combined_lower:
                    score = 70
                elif len(tokens) > 1 and all(tok in combined_lower for tok in tokens):
                    score = 65
                elif q_norm and q_norm in f"{title_norm}{artist_norm}":
                    score = 60

                if score > 0:
                    seen_hashes.add(h)
                    copy_track = dict(t)
                    copy_track["source"] = f"个人歌单《{pl_name}》"
                    scored.append((score, copy_track))

        if scored:
            scored.sort(key=lambda item: item[0], reverse=True)
            return [item[1] for item in scored], True

        remote_tracks = await self.search_global(
            raw_q, filter_noise_versions=filter_noise_versions
        )
        return remote_tracks, False

    def _get_session(self, session_id: str) -> _SessionState:
        sid = str(session_id or "default")
        if sid in self._sessions:
            self._sessions.move_to_end(sid)
            return self._sessions[sid]
        state = _SessionState()
        self._sessions[sid] = state
        while len(self._sessions) > _MAX_SESSIONS:
            self._sessions.popitem(last=False)
        return state

    def record_search(
        self,
        session_id: str,
        query: str,
        candidates: list[dict[str, Any]],
        index: int = 0,
        from_playlist: bool = False,
    ) -> None:
        state = self._get_session(session_id)
        state.candidates = [dict(c) for c in candidates]
        state.index = index
        state.last_query = query
        state.from_playlist = from_playlist

    def record_sent(
        self,
        session_id: str,
        song_hash: str,
        track: dict[str, Any] | None = None,
    ) -> None:
        state = self._get_session(session_id)
        if track is not None:
            state.last_track = dict(track)
        if not song_hash:
            return
        if song_hash not in state.recent_hashes:
            state.recent_hashes.append(song_hash)

    def get_last_played_track(self, session_id: str) -> dict[str, Any] | None:
        state = self._get_session(session_id)
        return dict(state.last_track) if state.last_track else None

    async def get_next_candidate(
        self, session_id: str, filter_noise_versions: bool = True
    ) -> dict[str, Any] | None:
        state = self._get_session(session_id)
        if not state.candidates:
            return None

        next_idx = state.index + 1
        if next_idx < len(state.candidates):
            state.index = next_idx
            return state.candidates[next_idx]

        # If playlist candidates exhausted, try expanding to global search
        if state.from_playlist:
            current = state.candidates[min(state.index, len(state.candidates) - 1)]
            tried_hashes = {c.get("hash") for c in state.candidates if c.get("hash")}
            fallback_query = (
                state.last_query
                or f"{current.get('title', '')} {current.get('artist', '')}".strip()
            )
            if fallback_query:
                remote = await self.client.search_songs(fallback_query, page=1, pagesize=25)
                if filter_noise_versions:
                    remote = self._filter_noise(remote, fallback_query)
                fresh = [t for t in remote if t.get("hash") and t["hash"] not in tried_hashes]
                if fresh:
                    state.candidates = fresh
                    state.index = 0
                    state.from_playlist = False
                    return fresh[0]

        return None

    def pick_random_track(
        self,
        session_id: str,
        playlist_name: str = "",
        exclude_hashes: set[str] | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        enabled = self.get_enabled_playlists()
        if not enabled:
            return None, None

        pool: list[tuple[dict[str, Any], str]] = []
        seen_hashes: set[str] = set()
        excluded = exclude_hashes or set()

        if playlist_name.strip():
            pl = self._match_enabled_playlist(playlist_name)
            if pl is None:
                return None, None
            pl_name = pl.get("name", "")
            for t in pl.get("tracks") or []:
                h = t.get("hash")
                if h and h not in seen_hashes and h not in excluded:
                    seen_hashes.add(h)
                    track_copy = dict(t)
                    track_copy["source"] = f"个人歌单《{pl_name}》"
                    pool.append((track_copy, pl_name))
        else:
            for pl in enabled:
                pl_name = pl.get("name", "")
                for t in pl.get("tracks") or []:
                    h = t.get("hash")
                    if h and h not in seen_hashes and h not in excluded:
                        seen_hashes.add(h)
                        track_copy = dict(t)
                        track_copy["source"] = f"个人歌单《{pl_name}》"
                        pool.append((track_copy, pl_name))

        if not pool:
            return None, None

        state = self._get_session(session_id)
        recent = set(state.recent_hashes)
        fresh = [item for item in pool if item[0].get("hash") not in recent]

        if not fresh:
            last_hash = state.recent_hashes[-1] if state.recent_hashes else None
            fresh = [item for item in pool if item[0].get("hash") != last_hash] or pool

        chosen_track, chosen_pl_name = random.choice(fresh)
        return chosen_track, chosen_pl_name
