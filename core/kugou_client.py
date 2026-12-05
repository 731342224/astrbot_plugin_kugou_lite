from __future__ import annotations

import asyncio
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiohttp
from astrbot.api import logger

from .kugou_crypto import (
    LITE_APPID,
    LITE_CLIENTVER,
    SRCAPPID,
    calculate_mid,
    generate_guid,
    playlist_aes_decrypt,
    playlist_aes_encrypt,
    random_alnum,
    render_qr_data_uri,
    rsa_encrypt_pkcs1,
    rsa_encrypt_raw,
    sign_key,
    signature_android_params,
    signature_web_params,
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_AUTH_ERROR_CODES = {20010, 20011, 20012, 30001}
_GATEWAY_URL = "https://gateway.kugou.com"
_LOGIN_URL = "https://login-user.kugou.com"
_USERSERVICE_URL = "https://userservice.kugou.com"
_VIP_URL = "https://kugouvip.kugou.com"
_DEFAULT_UA = "Android15-1070-11083-46-0-DiscoveryDRADProtocol-wifi"
_CN_TZ = timezone(timedelta(hours=8))


class KugouApiError(Exception):
    """Raised when KuGou direct API returns an error or network failure."""


class KugouAuthError(KugouApiError):
    """Raised when login credentials are missing, expired, or rejected."""


def _strip_html(text: Any) -> str:
    if not text:
        return ""
    return _HTML_TAG_RE.sub("", str(text)).strip()


def _normalize_cover_url(url: Any, size: int = 400) -> str:
    if not url:
        return ""
    return str(url).strip().replace("{size}", str(size))


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def _read_json_sync(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_vip_timestamp(value: Any) -> tuple[int, str]:
    if value is None or value == "" or value == 0:
        return 0, ""
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
        num = int(float(value))
        if num <= 0:
            return 0, ""
        ts = num // 1000 if num > 10_000_000_000 else num
        dt = datetime.fromtimestamp(ts, tz=_CN_TZ)
        return ts, dt.strftime("%Y-%m-%d %H:%M:%S")

    text = str(value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=_CN_TZ)
            return int(dt.timestamp()), dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return 0, ""


def _map_vip_product_label(raw_type: Any, is_active: bool) -> str:
    if not is_active:
        return "未开通"
    code = str(raw_type or "").strip().lower()
    if "svip" in code:
        return "概念版 SVIP"
    if code in ("dvip", "qvip", "concept", "vip", "1", "6"):
        return "概念版 VIP"
    if code:
        return f"酷狗 VIP ({code})"
    return "酷狗 VIP"


def _parse_vip_payload(payload: dict[str, Any]) -> dict[str, Any]:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    now_ts = int(time.time())
    best_ts = 0
    best_str = ""
    best_type: Any = ""

    def consider(end_val: Any, ptype: Any, flag: Any = 1) -> None:
        nonlocal best_ts, best_str, best_type
        ts, formatted = _parse_vip_timestamp(end_val)
        if ts > now_ts and _to_int(flag, 1) != 0:
            if ts > best_ts:
                best_ts = ts
                best_str = formatted
                best_type = ptype

    busi_vip = data.get("busi_vip")
    if isinstance(busi_vip, list):
        for entry in busi_vip:
            if not isinstance(entry, dict):
                continue
            end_val = (
                entry.get("vip_end_time")
                or entry.get("end_time")
                or entry.get("svip_end_time")
                or entry.get("m_end_time")
            )
            ptype = entry.get("product_type") or entry.get("busi_type") or entry.get("vip_type")
            flag = entry.get("is_vip", 1)
            consider(end_val, ptype, flag)

    for field in ("svip_end_time", "vip_end_time", "m_end_time", "roam_end_time", "end_time"):
        if data.get(field):
            consider(
                data.get(field),
                data.get("product_type") or data.get("vip_type") or field.split("_")[0],
                data.get("is_vip", 1),
            )

    is_active = best_ts > now_ts
    return {
        "is_vip": is_active,
        "vip_type": _map_vip_product_label(best_type, is_active),
        "expire_time": best_str,
        "expire_timestamp": best_ts,
        "checked_at": float(now_ts),
    }


def _split_title_artist(raw_name: str, fallback_artist: str = "") -> tuple[str, str]:
    clean_name = _strip_html(raw_name)
    clean_artist = _strip_html(fallback_artist)
    if " - " in clean_name:
        left, right = clean_name.split(" - ", 1)
        left = left.strip()
        right = right.strip()
        if not clean_artist and left:
            return right or clean_name, left
        if clean_artist and left.lower() == clean_artist.lower() and right:
            return right, clean_artist
        if clean_artist and right and left:
            norm_left = re.sub(r"[\s/&、,]+", "", left.lower())
            norm_artist = re.sub(r"[\s/&、,]+", "", clean_artist.lower())
            if norm_left == norm_artist:
                return right, clean_artist
    return clean_name, clean_artist or "未知歌手"


def _normalize_track(raw: dict[str, Any], source: str = "") -> dict[str, Any]:
    song_hash = str(
        raw.get("hash")
        or raw.get("FileHash")
        or raw.get("audio_hash")
        or ""
    ).strip()
    hq_hash = str(raw.get("HQFileHash") or raw.get("hq_hash") or "").strip()

    singer_names: list[str] = []
    singer_info = raw.get("singerinfo") or raw.get("authors") or []
    if isinstance(singer_info, list):
        for s in singer_info:
            if isinstance(s, dict):
                sname = _strip_html(s.get("name") or s.get("author_name") or "")
                if sname:
                    singer_names.append(sname)
            elif isinstance(s, str) and s.strip():
                singer_names.append(_strip_html(s))

    artist_raw = " / ".join(singer_names) if singer_names else _strip_html(
        raw.get("author_name")
        or raw.get("SingerName")
        or raw.get("singername")
        or raw.get("artist")
        or ""
    )
    raw_title = _strip_html(
        raw.get("songname")
        or raw.get("SongName")
        or raw.get("name")
        or raw.get("title")
        or raw.get("FileName")
        or ""
    )
    title, artist = _split_title_artist(raw_title, artist_raw)

    album = ""
    album_id = _to_int(raw.get("album_id") or raw.get("AlbumID"), 0)
    album_audio_id = _to_int(
        raw.get("album_audio_id") or raw.get("MixSongID") or raw.get("Audioid"), 0
    )
    albuminfo = raw.get("albuminfo")
    if isinstance(albuminfo, dict):
        album = _strip_html(albuminfo.get("name") or "")
        if not album_id:
            album_id = _to_int(albuminfo.get("id"), 0)
    if not album:
        album = _strip_html(
            raw.get("album_name")
            or raw.get("AlbumName")
            or raw.get("album")
            or ""
        )

    cover_raw = (
        raw.get("trans_param", {}).get("union_cover")
        if isinstance(raw.get("trans_param"), dict)
        else ""
    )
    if not cover_raw:
        cover_raw = (
            raw.get("cover")
            or raw.get("sizable_cover")
            or raw.get("Image")
            or raw.get("img")
            or raw.get("album_img")
            or raw.get("cover_url")
            or ""
        )
    cover_url = _normalize_cover_url(cover_raw, size=400)

    raw_dur = _to_int(
        raw.get("timelen")
        or raw.get("duration")
        or raw.get("Duration")
        or raw.get("time_length")
        or 0
    )
    duration_sec = raw_dur // 1000 if raw_dur > 10000 else raw_dur

    track: dict[str, Any] = {
        "hash": song_hash,
        "title": title or "未知歌曲",
        "artist": artist or "未知歌手",
        "album": album,
        "album_id": album_id,
        "album_audio_id": album_audio_id,
        "cover_url": cover_url,
        "duration": max(0, duration_sec),
    }
    if hq_hash and hq_hash != song_hash:
        track["hq_hash"] = hq_hash
    if source:
        track["source"] = source
    return track


class KugouClient:
    """Pure-Python direct async HTTP client for Kugou Lite (appid=3116)."""

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.auth_path = self.data_dir / "auth.json"
        self._session: aiohttp.ClientSession | None = None
        self._vip_lock = asyncio.Lock()
        self._auth: dict[str, Any] = {}
        self._load_auth_sync()
        self._ensure_device_identity_sync()

    def _load_auth_sync(self) -> None:
        try:
            self._auth = _read_json_sync(self.auth_path)
        except Exception as exc:
            logger.warning(f"[kugou_lite] 读取 auth.json 失败，已重置: {exc}")
            self._auth = {}

    def _ensure_device_identity_sync(self) -> None:
        changed = False
        if not self._auth.get("guid"):
            self._auth["guid"] = generate_guid()
            changed = True
        if not self._auth.get("mid"):
            self._auth["mid"] = calculate_mid(str(self._auth["guid"]))
            changed = True
        if not self._auth.get("dev"):
            self._auth["dev"] = random_alnum(10, lower=False).upper()
            changed = True
        if changed:
            try:
                _atomic_write_json(self.auth_path, dict(self._auth))
            except Exception as exc:
                logger.debug(f"[kugou_lite] 初始化设备指纹落盘跳过: {exc}")

    async def _save_auth(self) -> None:
        snapshot = dict(self._auth)
        await asyncio.to_thread(_atomic_write_json, self.auth_path, snapshot)

    async def clear_auth(self) -> None:
        for key in ("token", "userid", "nickname", "avatar", "vip"):
            self._auth.pop(key, None)
        await self._save_auth()

    def get_cached_vip(self) -> dict[str, Any]:
        raw = self._auth.get("vip")
        vip = dict(raw) if isinstance(raw, dict) else {}
        expire_ts = _to_int(vip.get("expire_timestamp"), 0)
        now_ts = int(time.time())
        is_vip = bool(expire_ts > now_ts) if expire_ts > 0 else bool(vip.get("is_vip", False))
        return {
            "is_vip": is_vip,
            "vip_type": str(vip.get("vip_type") or ("概念版 VIP" if is_vip else "未开通")) if is_vip else "未开通",
            "expire_time": str(vip.get("expire_time") or ""),
            "expire_timestamp": expire_ts,
            "checked_at": float(vip.get("checked_at") or 0.0),
            "last_checkin_date": str(vip.get("last_checkin_date") or ""),
            "last_checkin_at": float(vip.get("last_checkin_at") or 0.0),
            "last_checkin_message": str(vip.get("last_checkin_message") or ""),
        }

    def has_auth(self) -> bool:
        return bool(self._auth.get("token") and self._auth.get("userid"))

    def get_public_user(self) -> dict[str, Any]:
        return {
            "logged_in": self.has_auth(),
            "userid": str(self._auth.get("userid") or ""),
            "nickname": str(self._auth.get("nickname") or ""),
            "avatar": str(self._auth.get("avatar") or ""),
        }

    async def get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=20, connect=8)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    @staticmethod
    def _is_auth_failure(payload: dict[str, Any], http_status: int) -> bool:
        if http_status in (401, 403):
            return True
        error_code = _to_int(payload.get("error_code"), 0)
        if error_code in _AUTH_ERROR_CODES:
            return True
        msg = str(
            payload.get("error_msg")
            or payload.get("errmsg")
            or payload.get("msg")
            or ""
        ).lower()
        return any(k in msg for k in ("token", "未登录", "登录失效", "unauthorized"))

    async def _kugou_request(
        self,
        method: str,
        path: str,
        *,
        base_url: str = _GATEWAY_URL,
        params: dict[str, Any] | None = None,
        data: Any = None,
        extra_headers: dict[str, str] | None = None,
        encrypt_type: str = "android",
        encrypt_key: bool = False,
        not_signature: bool = False,
        require_auth: bool = False,
        dfid_override: str | None = None,
        raw_response: bool = False,
        timeout_sec: float | None = None,
    ) -> Any:
        if require_auth and not self.has_auth():
            raise KugouAuthError("尚未登录酷狗概念版，请前往 AstrBot WebUI 插件控制面板扫码登录。")

        dfid = dfid_override or str(self._auth.get("dfid") or "-")
        mid = str(self._auth.get("mid") or "")
        token = str(self._auth.get("token") or "")
        userid = _to_int(self._auth.get("userid"), 0)
        clienttime = int(time.time())

        req_params: dict[str, Any] = {
            "dfid": dfid,
            "mid": mid,
            "uuid": "-",
            "appid": LITE_APPID,
            "clientver": LITE_CLIENTVER,
            "clienttime": clienttime,
        }
        if token:
            req_params["token"] = token
        if userid:
            req_params["userid"] = userid
        if params:
            req_params.update(params)

        if encrypt_key:
            req_params["key"] = sign_key(
                str(req_params.get("hash") or ""),
                mid,
                req_params.get("userid", 0),
                req_params.get("appid", LITE_APPID),
            )

        body_bytes: bytes | None = None
        sig_body: str | bytes = ""
        content_type: str | None = None
        if data is not None:
            if isinstance(data, dict):
                sig_body = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                body_bytes = sig_body.encode("utf-8")
                content_type = "application/json;charset=utf-8"
            elif isinstance(data, bytes):
                sig_body = data
                body_bytes = data
                content_type = "text/plain;charset=utf-8"
            else:
                sig_body = str(data)
                body_bytes = sig_body.encode("utf-8")
                content_type = "text/plain;charset=utf-8"

        if not not_signature and "signature" not in req_params:
            if encrypt_type == "web":
                req_params["signature"] = signature_web_params(
                    req_params,
                    sig_body.decode("utf-8", errors="ignore")
                    if isinstance(sig_body, bytes)
                    else str(sig_body),
                )
            else:
                req_params["signature"] = signature_android_params(req_params, sig_body)

        headers: dict[str, str] = {
            "User-Agent": _DEFAULT_UA,
            "dfid": dfid,
            "clienttime": str(req_params["clienttime"]),
            "mid": mid,
            "kg-rc": "1",
            "kg-thash": "5d816a0",
            "kg-rec": "1",
            "kg-rf": "B9EDA08A64250DEFFBCADDEE00F8F25F",
        }
        if content_type:
            headers["Content-Type"] = content_type
        if extra_headers:
            headers.update(extra_headers)

        session = await self.get_session()
        url = f"{base_url.rstrip('/')}{path}"
        req_timeout = (
            aiohttp.ClientTimeout(total=timeout_sec)
            if timeout_sec is not None
            else None
        )

        try:
            async with session.request(
                method.upper(),
                url,
                params=req_params,
                data=body_bytes,
                headers=headers,
                timeout=req_timeout,
            ) as resp:
                raw_bytes = await resp.read()
                if raw_response:
                    if resp.status >= 400:
                        raise KugouApiError(f"酷狗接口 HTTP {resp.status} ({path})")
                    return raw_bytes

                text = raw_bytes.decode("utf-8", errors="replace")
                try:
                    payload = json.loads(text) if text else {}
                except json.JSONDecodeError as exc:
                    raise KugouApiError(
                        f"酷狗接口响应解析失败 ({resp.status}): {text[:200]}"
                    ) from exc

                if not isinstance(payload, dict):
                    raise KugouApiError(f"酷狗接口返回异常结构: {type(payload).__name__}")

                if self._is_auth_failure(payload, resp.status):
                    raise KugouAuthError("酷狗概念版登录已过期或无效，请在 WebUI 控制面板重新扫码。")

                error_code = _to_int(payload.get("error_code"), 0)
                status_val = payload.get("status")
                if resp.status >= 400 or status_val == 0 or (error_code != 0):
                    err_msg = (
                        payload.get("error_msg")
                        or payload.get("errmsg")
                        or payload.get("msg")
                        or f"status={status_val}, error_code={error_code}"
                    )
                    raise KugouApiError(f"酷狗接口返回错误 ({path}): {err_msg}")

                return payload
        except (KugouApiError, KugouAuthError):
            raise
        except asyncio.TimeoutError as exc:
            raise KugouApiError(f"直连酷狗服务器超时 ({path})") from exc
        except aiohttp.ClientError as exc:
            raise KugouApiError(f"直连酷狗服务器失败 ({path}): {exc}") from exc

    async def ensure_dfid(self) -> str:
        existing = str(self._auth.get("dfid") or "").strip()
        if existing and existing != "-":
            return existing

        guid = str(self._auth.get("guid") or generate_guid())
        device_info = {
            "availableRamSize": 4983533568,
            "availableRomSize": 48114719,
            "availableSDSize": 48114717,
            "basebandVer": "",
            "batteryLevel": 100,
            "batteryStatus": 3,
            "brand": "Redmi",
            "buildSerial": "unknown",
            "device": "marble",
            "imei": guid,
            "imsi": "",
            "manufacturer": "Xiaomi",
            "uuid": guid,
            "accelerometer": False,
            "accelerometerValue": "",
            "gravity": False,
            "gravityValue": "",
            "gyroscope": False,
            "gyroscopeValue": "",
            "light": False,
            "lightValue": "",
            "magnetic": False,
            "magneticValue": "",
            "orientation": False,
            "orientationValue": "",
            "pressure": False,
            "pressureValue": "",
            "step_counter": False,
            "step_counterValue": "",
            "temperature": False,
            "temperatureValue": "",
        }
        aes_key, encrypted_b64 = playlist_aes_encrypt(device_info)
        p_hex = rsa_encrypt_pkcs1(
            {
                "aes": aes_key,
                "uid": _to_int(self._auth.get("userid"), 0),
                "token": str(self._auth.get("token") or ""),
            }
        )

        raw_bytes = await self._kugou_request(
            "POST",
            "/risk/v3/r_register_dev",
            base_url=_USERSERVICE_URL,
            params={"part": 1, "platid": 1, "p": p_hex},
            data=encrypted_b64,
            encrypt_type="android",
            raw_response=True,
            timeout_sec=10,
        )
        decrypted = playlist_aes_decrypt(raw_bytes, aes_key)
        if not isinstance(decrypted, dict):
            raise KugouApiError("设备注册响应解密失败")
        data = decrypted.get("data") if isinstance(decrypted.get("data"), dict) else {}
        new_dfid = str(data.get("dfid") or "").strip()
        if new_dfid:
            self._auth["dfid"] = new_dfid
            await self._save_auth()
        return new_dfid

    async def check_health(self) -> dict[str, Any]:
        started = time.monotonic()
        try:
            # Verify connectivity against Kugou gateway / user registration
            if not self._auth.get("dfid"):
                await self.ensure_dfid()
            else:
                await self._kugou_request(
                    "GET",
                    "/v2/qrcode",
                    base_url=_LOGIN_URL,
                    params={
                        "appid": 1001,
                        "type": 1,
                        "plat": 4,
                        "qrcode_txt": f"https://h5.kugou.com/apps/loginQRCode/html/index.html?appid={LITE_APPID}&",
                        "srcappid": SRCAPPID,
                    },
                    encrypt_type="web",
                    timeout_sec=6,
                )
            latency_ms = int((time.monotonic() - started) * 1000)
            return {
                "online": True,
                "latency_ms": latency_ms,
                "mode": "direct",
                "api_base_url": "内置直连（酷狗概念版）",
                "error": None,
            }
        except Exception as exc:
            return {
                "online": False,
                "latency_ms": None,
                "mode": "direct",
                "api_base_url": "内置直连（酷狗概念版）",
                "error": str(exc),
            }

    async def create_qr(self) -> dict[str, str]:
        resp = await self._kugou_request(
            "GET",
            "/v2/qrcode",
            base_url=_LOGIN_URL,
            params={
                "appid": 1001,
                "type": 1,
                "plat": 4,
                "qrcode_txt": f"https://h5.kugou.com/apps/loginQRCode/html/index.html?appid={LITE_APPID}&",
                "srcappid": SRCAPPID,
            },
            encrypt_type="web",
        )
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        key = str(data.get("qrcode") or "").strip()
        if not key:
            raise KugouApiError("酷狗服务端未返回二维码 key")

        qr_url = f"https://h5.kugou.com/apps/loginQRCode/html/index.html?qrcode={key}"
        qrimg = await asyncio.to_thread(render_qr_data_uri, qr_url)
        return {"key": key, "qrimg": qrimg, "url": qr_url}

    async def check_qr(self, key: str) -> dict[str, Any]:
        resp = await self._kugou_request(
            "GET",
            "/v2/get_userinfo_qrcode",
            base_url=_LOGIN_URL,
            params={
                "plat": 4,
                "appid": LITE_APPID,
                "srcappid": SRCAPPID,
                "qrcode": key,
                "dev": str(self._auth.get("dev") or ""),
            },
            encrypt_type="web",
        )
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        raw_status = _to_int(data.get("status"), -1)

        if raw_status == 0:
            return {"status": "expired", "raw_status": 0, "message": "二维码已过期，请刷新重试"}
        if raw_status == 1:
            return {"status": "waiting", "raw_status": 1, "message": "等待酷狗概念版 App 扫码"}
        if raw_status == 2:
            return {
                "status": "scanned",
                "raw_status": 2,
                "message": "已扫码，请在手机上确认登录",
                "nickname": str(data.get("nickname") or ""),
                "pic": _normalize_cover_url(data.get("pic") or "", size=240),
            }
        if raw_status == 4:
            token = str(data.get("token") or "").strip()
            userid = str(data.get("userid") or "").strip()
            if not token or not userid:
                raise KugouApiError("扫码成功但未返回 token 或 userid")
            self._auth["token"] = token
            self._auth["userid"] = userid
            if data.get("nickname"):
                self._auth["nickname"] = str(data["nickname"])
            if data.get("pic"):
                self._auth["avatar"] = _normalize_cover_url(data["pic"], size=240)
            await self._save_auth()

            try:
                await self.get_user_detail()
            except Exception as exc:
                logger.warning(f"[kugou_lite] 登录后拉取用户详情失败: {exc}")

            return {
                "status": "success",
                "raw_status": 4,
                "message": "登录成功",
                "user": self.get_public_user(),
            }

        return {
            "status": "waiting",
            "raw_status": raw_status,
            "message": str(data.get("msg") or resp.get("msg") or "等待扫码中"),
        }

    async def get_user_detail(self) -> dict[str, Any]:
        if not self.has_auth():
            raise KugouAuthError("尚未登录酷狗概念版，请前往 AstrBot WebUI 插件控制面板扫码登录。")

        ts = int(time.time())
        token = str(self._auth.get("token") or "")
        userid = _to_int(self._auth.get("userid"), 0)
        pk = rsa_encrypt_raw({"token": token, "clienttime": ts}).upper()

        resp = await self._kugou_request(
            "POST",
            "/v3/get_my_info",
            params={"plat": 1},
            data={
                "visit_time": ts,
                "usertype": 1,
                "p": pk,
                "userid": userid,
            },
            extra_headers={"x-router": "usercenter.kugou.com"},
            encrypt_type="android",
            require_auth=True,
        )
        data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        nickname = str(
            data.get("nickname")
            or data.get("username")
            or self._auth.get("nickname")
            or f"用户 {userid}"
        ).strip()
        avatar = _normalize_cover_url(
            data.get("pic")
            or data.get("avatar")
            or data.get("headimg")
            or self._auth.get("avatar")
            or "",
            size=240,
        )
        self._auth["nickname"] = nickname
        self._auth["avatar"] = avatar
        await self._save_auth()
        return self.get_public_user()

    async def get_user_playlists(self) -> list[dict[str, Any]]:
        if not self.has_auth():
            raise KugouAuthError("尚未登录酷狗概念版，请前往 AstrBot WebUI 插件控制面板扫码登录。")

        userid_str = str(self._auth.get("userid") or "")
        userid_int = _to_int(userid_str, 0)
        token = str(self._auth.get("token") or "")

        all_playlists: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        page = 1
        pagesize = 100

        while page <= 20:
            resp = await self._kugou_request(
                "POST",
                "/v7/get_all_list",
                params={"plat": 1, "userid": userid_int, "token": token},
                data={
                    "userid": userid_int,
                    "token": token,
                    "total_ver": 979,
                    "type": 2,
                    "page": page,
                    "pagesize": pagesize,
                },
                extra_headers={"x-router": "cloudlist.service.kugou.com"},
                encrypt_type="android",
                require_auth=True,
            )
            data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
            items = data.get("info") or data.get("list") or []
            if not isinstance(items, list) or not items:
                break

            for item in items:
                if not isinstance(item, dict):
                    continue
                pid = str(item.get("global_collection_id") or item.get("listid") or "").strip()
                listid = str(item.get("listid") or "").strip()
                name = str(item.get("name") or item.get("listname") or "").strip()
                if not pid or not name or pid in seen_ids:
                    continue
                seen_ids.add(pid)

                creator_id = str(item.get("list_create_userid") or item.get("userid") or "").strip()
                is_created = (
                    (bool(userid_str) and creator_id == userid_str)
                    or item.get("type") == 1
                    or item.get("source") == 1
                )
                all_playlists.append(
                    {
                        "id": pid,
                        "listid": listid,
                        "name": name,
                        "count": _to_int(item.get("count") or item.get("songcount"), 0),
                        "cover_url": _normalize_cover_url(
                            item.get("pic") or item.get("cover") or item.get("img"), size=240
                        ),
                        "source_type": "自建" if is_created else "收藏",
                    }
                )

            if len(items) < pagesize:
                break
            page += 1

        return all_playlists

    async def get_playlist_tracks(self, playlist_id: str) -> list[dict[str, Any]]:
        tracks: list[dict[str, Any]] = []
        seen_hashes: set[str] = set()
        page = 1
        pagesize = 100

        while page <= 50:
            resp = await self._kugou_request(
                "GET",
                "/pubsongs/v2/get_other_list_file_nofilt",
                params={
                    "area_code": 1,
                    "begin_idx": (page - 1) * pagesize,
                    "plat": 1,
                    "type": 1,
                    "mode": 1,
                    "personal_switch": 1,
                    "extend_fields": "abtags,hot_cmt,popularization",
                    "pagesize": pagesize,
                    "global_collection_id": playlist_id,
                },
                encrypt_type="android",
                require_auth=True,
            )
            data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
            items = data.get("songs") or data.get("info") or data.get("list") or []
            if not isinstance(items, list) or not items:
                break

            for raw in items:
                if not isinstance(raw, dict):
                    continue
                norm = _normalize_track(raw)
                if not norm["hash"] or norm["hash"] in seen_hashes:
                    continue
                seen_hashes.add(norm["hash"])
                tracks.append(norm)

            if len(items) < pagesize:
                break
            page += 1

        return tracks

    async def search_songs(
        self, keywords: str, page: int = 1, pagesize: int = 25
    ) -> list[dict[str, Any]]:
        resp = await self._kugou_request(
            "GET",
            "/v2/search/song",
            params={
                "keyword": keywords,
                "page": page,
                "pagesize": pagesize,
                "platform": "AndroidFilter",
                "iscorrection": 1,
                "privilegefilter": 0,
                "area_code": 1,
                "dopicfull": 1,
                "clientver": 201,
            },
            extra_headers={"x-router": "complexsearch.kugou.com"},
            encrypt_type="android",
            require_auth=False,
        )
        data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        items = data.get("lists") or data.get("info") or data.get("songs") or []
        if not isinstance(items, list):
            return []

        results: list[dict[str, Any]] = []
        seen_hashes: set[str] = set()
        for raw in items:
            if not isinstance(raw, dict):
                continue
            norm = _normalize_track(raw, source="全网搜索")
            if not norm["hash"] or norm["hash"] in seen_hashes:
                continue
            seen_hashes.add(norm["hash"])
            results.append(norm)
        return results

    @staticmethod
    def _extract_urls(payload: dict[str, Any], data: dict[str, Any]) -> list[str]:
        candidates: list[str] = []
        for container in (data, payload):
            for field in ("url", "backupUrl", "backup_url"):
                val = container.get(field)
                if isinstance(val, str) and val.strip():
                    candidates.append(val.strip())
                elif isinstance(val, list):
                    for item in val:
                        if isinstance(item, str) and item.strip():
                            candidates.append(item.strip())
        unique: list[str] = []
        for u in candidates:
            if u not in unique:
                unique.append(u)
        return unique

    async def get_song_url(
        self,
        song_hash: str,
        quality: str = "320",
        free_part: bool = False,
        album_id: int = 0,
        album_audio_id: int = 0,
    ) -> dict[str, Any]:
        dfid = ""
        try:
            dfid = await self.ensure_dfid()
        except Exception as exc:
            logger.debug(f"[kugou_lite] 获取 dfid 跳过，使用临时 dfid: {exc}")
        if not dfid or dfid == "-":
            dfid = random_alnum(24, lower=True)

        try:
            resp = await self._kugou_request(
                "GET",
                "/v5/url",
                params={
                    "album_id": _to_int(album_id, 0),
                    "area_code": 1,
                    "hash": song_hash.lower(),
                    "ssa_flag": "is_fromtrack",
                    "version": 11430,
                    "page_id": 967177915,
                    "quality": quality,
                    "album_audio_id": _to_int(album_audio_id, 0),
                    "behavior": "play",
                    "pid": 411,
                    "cmd": 26,
                    "pidversion": 3001,
                    "IsFreePart": 1 if free_part else 0,
                    "ppage_id": "356753938,823673182,967485191",
                    "cdnBackup": 1,
                    "module": "",
                    "clientver": 11430,
                },
                extra_headers={"x-router": "trackercdn.kugou.com"},
                encrypt_type="android",
                encrypt_key=True,
                dfid_override=dfid,
                require_auth=False,
            )
            data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
            urls = self._extract_urls(resp, data)
        except KugouAuthError:
            raise
        except KugouApiError as exc:
            msg = str(exc)
            if "超时" in msg or "失败" in msg and "返回错误" not in msg:
                raise
            resp = {}
            data = {}
            urls = []
            if str(quality) != "128":
                return await self.get_song_url(
                    song_hash,
                    quality="128",
                    free_part=free_part,
                    album_id=album_id,
                    album_audio_id=album_audio_id,
                )
            if not free_part:
                return await self.get_song_url(
                    song_hash,
                    quality="128",
                    free_part=True,
                    album_id=album_id,
                    album_audio_id=album_audio_id,
                )
            raise KugouApiError(f"无法获取歌曲音频链接: {msg}") from exc

        if not urls and str(quality) == "320":
            return await self.get_song_url(
                song_hash,
                quality="128",
                free_part=free_part,
                album_id=album_id,
                album_audio_id=album_audio_id,
            )

        if not urls and not free_part:
            return await self.get_song_url(
                song_hash,
                quality="128",
                free_part=True,
                album_id=album_id,
                album_audio_id=album_audio_id,
            )

        if not urls:
            err_msg = str(
                resp.get("error_msg")
                or data.get("msg")
                or resp.get("msg")
                or "该歌曲暂不可用或受版权保护"
            )
            raise KugouApiError(f"无法获取歌曲音频链接: {err_msg}")

        hash_offset = data.get("hash_offset") or resp.get("hash_offset")
        clip_duration = 0
        has_clip_offset = False
        if isinstance(hash_offset, dict) and hash_offset:
            has_clip_offset = bool(
                hash_offset.get("clip_hash")
                or hash_offset.get("start_byte") is not None
            )
            start_ms = _to_int(hash_offset.get("start_ms"), 0)
            end_ms = _to_int(hash_offset.get("end_ms"), 0)
            if end_ms > start_ms:
                clip_duration = (end_ms - start_ms) // 1000

        raw_dur = _to_int(
            data.get("timeLength")
            or resp.get("timeLength")
            or data.get("duration")
            or resp.get("duration")
            or 0
        )
        duration_sec = raw_dur // 1000 if raw_dur > 10000 else raw_dur

        priv_status = _to_int(
            data.get("priv_status") if "priv_status" in data else resp.get("priv_status"),
            -1,
        )
        raw_status = _to_int(
            data.get("status") if "status" in data else resp.get("status"),
            1,
        )
        is_free_part_flag = bool(
            free_part
            or data.get("is_free_part")
            or resp.get("is_free_part")
            or data.get("free_part")
            or resp.get("free_part")
        )
        is_trial = bool(
            is_free_part_flag
            or has_clip_offset
            or (20 <= clip_duration <= 65)
            or priv_status in (0, 2, 5, 8)
            or raw_status in (2, 3)
        )

        file_size = _to_int(
            data.get("fileSize") or resp.get("fileSize") or data.get("filesize"),
            0,
        )
        ext = str(data.get("extName") or resp.get("extName") or "mp3").lower().lstrip(".")

        return {
            "urls": urls,
            "quality": str(quality),
            "file_size": file_size,
            "duration": duration_sec,
            "ext": ext or "mp3",
            "is_trial": is_trial,
        }

    async def get_vip_detail(self) -> dict[str, Any]:
        resp = await self._kugou_request(
            "GET",
            "/v1/get_union_vip",
            base_url=_VIP_URL,
            params={
                "busi_type": "concept",
                "opt_product_types": "dvip,qvip",
                "product_type": "svip",
            },
            encrypt_type="android",
            require_auth=True,
        )
        parsed = _parse_vip_payload(resp)
        prev = self._auth.get("vip") if isinstance(self._auth.get("vip"), dict) else {}
        merged = {
            **parsed,
            "last_checkin_date": str(prev.get("last_checkin_date") or ""),
            "last_checkin_at": float(prev.get("last_checkin_at") or 0.0),
            "last_checkin_message": str(prev.get("last_checkin_message") or ""),
        }
        self._auth["vip"] = merged
        await self._save_auth()
        return self.get_cached_vip()

    async def checkin_daily_vip(
        self,
        auto_upgrade: bool = True,
        force: bool = False,
        strategy: str = "daily",
    ) -> dict[str, Any]:
        if not self.has_auth():
            raise KugouAuthError("尚未登录酷狗概念版，请前往 AstrBot WebUI 插件控制面板扫码登录。")

        async with self._vip_lock:
            today = datetime.now(_CN_TZ).strftime("%Y-%m-%d")
            try:
                vip = await self.get_vip_detail()
            except KugouAuthError:
                raise
            except Exception as exc:
                if not force:
                    raise
                logger.debug(f"[kugou_lite] 签到前查询 VIP 状态失败，继续尝试签到: {exc}")
                vip = self.get_cached_vip()

            now_ts = int(time.time())
            if not force:
                if vip.get("last_checkin_date") == today:
                    return {
                        "claimed": False,
                        "upgraded": False,
                        "skipped": True,
                        "reason": "already_checked_today",
                        "message": "今日已执行过自动签到，跳过重复请求",
                        "vip": vip,
                    }
                if (
                    strategy == "when_expiring"
                    and vip.get("is_vip")
                    and _to_int(vip.get("expire_timestamp"), 0) > now_ts + 86400
                ):
                    return {
                        "claimed": False,
                        "upgraded": False,
                        "skipped": True,
                        "reason": "vip_active",
                        "message": f"当前 VIP 仍充足（到期：{vip.get('expire_time') or '有效中'}），按临期策略跳过签到",
                        "vip": vip,
                    }

            claimed = False
            upgraded = False
            message = ""

            try:
                await self._kugou_request(
                    "POST",
                    "/youth/v1/recharge/receive_vip_listen_song",
                    base_url=_GATEWAY_URL,
                    params={"source_id": 90139, "receive_day": today},
                    extra_headers={"Content-Type": "application/x-www-form-urlencoded"},
                    encrypt_type="android",
                    require_auth=True,
                )
                claimed = True
                message = "签到成功，已领取 1 天概念版 VIP"
            except KugouAuthError:
                raise
            except KugouApiError as exc:
                err_text = str(exc)
                if any(k in err_text for k in ("已领取", "重复", "已经领取", "上限", "次数")):
                    message = f"今日已领取或达上限（{err_text}）"
                else:
                    vip_store = dict(self._auth.get("vip") or {})
                    vip_store["last_checkin_date"] = today
                    vip_store["last_checkin_at"] = time.time()
                    vip_store["last_checkin_message"] = err_text
                    self._auth["vip"] = vip_store
                    await self._save_auth()
                    raise

            if auto_upgrade:
                try:
                    userid = _to_int(self._auth.get("userid"), 0)
                    await self._kugou_request(
                        "POST",
                        "/youth/v1/listen_song/upgrade_vip_reward",
                        base_url=_GATEWAY_URL,
                        params={"kugouid": userid, "ad_type": 1},
                        encrypt_type="android",
                        require_auth=True,
                    )
                    upgraded = True
                    if claimed:
                        message += "（并已升级畅听权益）"
                except KugouAuthError:
                    raise
                except Exception as exc:
                    logger.debug(f"[kugou_lite] 自动升级畅听 VIP 跳过: {exc}")

            vip_store = dict(self._auth.get("vip") or {})
            vip_store["last_checkin_date"] = today
            vip_store["last_checkin_at"] = time.time()
            vip_store["last_checkin_message"] = message
            self._auth["vip"] = vip_store
            await self._save_auth()

            try:
                refreshed = await self.get_vip_detail()
            except Exception as exc:
                logger.debug(f"[kugou_lite] 签到后刷新 VIP 到期时间跳过: {exc}")
                refreshed = self.get_cached_vip()

            return {
                "claimed": claimed,
                "upgraded": upgraded,
                "skipped": False,
                "message": message,
                "vip": refreshed,
            }
