from __future__ import annotations

import asyncio
import base64
import importlib
import json
import sys
import types
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

# Ensure package parent is importable
PLUGIN_DIR = Path(__file__).resolve().parent.parent
WORKSPACE_DIR = PLUGIN_DIR.parent
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_DIR))


def _install_astrbot_stubs(data_dir: Path) -> None:
    """Install minimal astrbot module stubs so main.py & core/* can be imported."""
    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    star_mod = types.ModuleType("astrbot.api.star")
    web_mod = types.ModuleType("astrbot.api.web")
    comp_mod = types.ModuleType("astrbot.api.message_components")

    class _Logger:
        def debug(self, *args, **kwargs):
            pass

        def info(self, *args, **kwargs):
            pass

        def warning(self, *args, **kwargs):
            pass

        def exception(self, *args, **kwargs):
            pass

    class AstrBotConfig(dict):
        pass

    class AstrMessageEvent:
        pass

    class MessageChain:
        def __init__(self, chain=None):
            self.chain = list(chain or [])

    class _Filter:
        @staticmethod
        def llm_tool(name: str = ""):
            def deco(fn):
                return fn

            return deco

        @staticmethod
        def command(name: str = ""):
            def deco(fn):
                return fn

            return deco

    class Context:
        def __init__(self):
            self.routes: list[tuple[str, Any, list[str], str]] = []
            self.sent_messages: list[tuple[str, Any]] = []

        def register_web_api(self, path, handler, methods, desc):
            self.routes.append((path, handler, methods, desc))

        async def send_message(self, umo, chain):
            self.sent_messages.append((umo, chain))

    class Star:
        def __init__(self, context):
            self.context = context

    class StarTools:
        _dir = data_dir

        @classmethod
        def get_data_dir(cls):
            return cls._dir

    class _Req:
        query: dict[str, Any] = {}
        _json: Any = {}

        async def json(self, default=None):
            return self._json if self._json is not None else default

    def json_response(data, status_code: int = 200):
        return {"status": "ok", "status_code": status_code, "data": data}

    def error_response(msg, status_code: int = 400):
        return {"status": "error", "status_code": status_code, "message": msg}

    def stream_response(gen, content_type="text/event-stream"):
        return {"stream": gen, "content_type": content_type}

    class Plain:
        def __init__(self, text: str):
            self.text = text

    class File:
        def __init__(self, file: str, name: str = ""):
            self.file = file
            self.name = name

    api_mod.logger = _Logger()
    api_mod.AstrBotConfig = AstrBotConfig
    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.MessageChain = MessageChain
    event_mod.filter = _Filter()
    star_mod.Context = Context
    star_mod.Star = Star
    star_mod.StarTools = StarTools
    web_mod.request = _Req()
    web_mod.json_response = json_response
    web_mod.error_response = error_response
    web_mod.stream_response = stream_response
    comp_mod.Plain = Plain
    comp_mod.File = File

    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = api_mod
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.star"] = star_mod
    sys.modules["astrbot.api.web"] = web_mod
    sys.modules["astrbot.api.message_components"] = comp_mod


def _run_inline(coro):
    """Drive async coroutines without starting a Windows event loop (safe in sandbox)."""
    try:
        coro.send(None)
    except StopIteration as exc:
        return exc.value
    raise RuntimeError("Coroutine yielded unexpectedly; ensure async I/O is mocked")


class _InlineTask:
    def __init__(self, coro):
        self._coro = coro
        self._done = False
        self._cancelled = False

    def done(self) -> bool:
        return self._done

    def cancel(self) -> bool:
        if self._done:
            return False
        self._cancelled = True
        self._coro.close()
        self._done = True
        return True

    def __await__(self):
        if self._cancelled:
            raise asyncio.CancelledError()
        try:
            return (yield from self._coro.__await__())
        finally:
            self._done = True


async def _inline_to_thread(fn, *args, **kwargs):
    return fn(*args, **kwargs)


def _inline_create_task(coro):
    return _InlineTask(coro)


async def _inline_gather(*awaitables, return_exceptions: bool = False):
    results = []
    for aw in awaitables:
        try:
            results.append(await aw)
        except Exception as exc:
            if return_exceptions:
                results.append(exc)
            else:
                raise
    return results


@pytest.fixture(autouse=True)
def _patch_to_thread(monkeypatch):
    monkeypatch.setattr(asyncio, "to_thread", _inline_to_thread)
    monkeypatch.setattr(asyncio, "create_task", _inline_create_task)
    monkeypatch.setattr(asyncio, "gather", _inline_gather)


@pytest.fixture
def plugin_env(tmp_path):
    _install_astrbot_stubs(tmp_path / "data")
    import astrbot_plugin_kugou_lite.core as core_pkg
    import astrbot_plugin_kugou_lite.core.kugou_crypto as kugou_crypto
    import astrbot_plugin_kugou_lite.core.kugou_client as kugou_client
    import astrbot_plugin_kugou_lite.core.audio_manager as audio_manager
    import astrbot_plugin_kugou_lite.core.playlist_store as playlist_store
    import astrbot_plugin_kugou_lite.main as plugin_main

    importlib.reload(kugou_crypto)
    importlib.reload(kugou_client)
    importlib.reload(audio_manager)
    importlib.reload(playlist_store)
    importlib.reload(core_pkg)
    importlib.reload(plugin_main)
    return types.SimpleNamespace(
        tmp_path=tmp_path,
        crypto=kugou_crypto,
        client_mod=kugou_client,
        audio_mod=audio_manager,
        store_mod=playlist_store,
        main_mod=plugin_main,
    )


# ------------------------------------------------------------------
# 1. kugou_crypto tests
# ------------------------------------------------------------------


def test_crypto_login_aes_and_krc(plugin_env):
    c = plugin_env.crypto
    temp_key, cipher_hex = c.login_aes_encrypt({"clienttime": 12345, "token": "abc"})
    assert len(temp_key) == 16
    assert c.login_aes_decrypt(cipher_hex, temp_key) == {"clienttime": 12345, "token": "abc"}

    # Fixed-key encryption should produce deterministic hex
    k2, hex2 = c.login_aes_encrypt({}, key=c.LOGIN_LITE_AES_KEY, iv=c.LOGIN_LITE_AES_IV)
    assert k2 == c.LOGIN_LITE_AES_KEY
    assert len(hex2) == 32

    # Playlist AES round-trip
    pkey, pb64 = c.playlist_aes_encrypt({"dfid": "test"})
    assert c.playlist_aes_decrypt(pb64, pkey) == {"dfid": "test"}

    # KRC decode + LRC conversion
    krc_raw = "[id:123]\n[ti:晴天]\n[1000,2000]<0,500,0>故事<500,500,0>的小黄花"
    compressed = zlib.compress(krc_raw.encode("utf-8"))
    xor_key = bytes([64, 71, 97, 119, 94, 50, 116, 71, 81, 54, 49, 45, 206, 210, 110, 105])
    xored = bytes(b ^ xor_key[i % len(xor_key)] for i, b in enumerate(compressed))
    b64_krc = base64.b64encode(b"krc1" + xored).decode("ascii")

    decoded = c.decode_krc(b64_krc)
    assert "[1000,2000]" in decoded
    lrc = c.krc_to_lrc(decoded)
    assert "[ti:晴天]" in lrc
    assert "[id:123]" not in lrc
    assert "[00:01.00]故事的小黄花" in lrc

    # Signatures
    assert len(c.signature_android_params({"a": 1, "b": "x"})) == 32
    assert len(c.signature_web_params({"a": 1, "b": "x"})) == 32
    assert len(c.sign_key("hash1", "mid1", 123)) == 32


# ------------------------------------------------------------------
# 2. kugou_client tests
# ------------------------------------------------------------------


def test_client_atomic_write_and_auth_failure(plugin_env):
    cm = plugin_env.client_mod
    target = plugin_env.tmp_path / "data" / "atomic.json"
    cm._atomic_write_json(target, {"ok": True}, private=True)
    assert json.loads(target.read_text("utf-8")) == {"ok": True}
    # No leftover temp files
    assert [p.name for p in target.parent.iterdir()] == ["atomic.json"]

    # _is_auth_failure should not trigger on bare "token" in unrelated message
    assert cm.KugouClient._is_auth_failure({"error_msg": "get token price ok"}, 200) is False
    assert cm.KugouClient._is_auth_failure({"error_msg": "token失效"}, 200) is True
    assert cm.KugouClient._is_auth_failure({"error_code": 20010}, 200) is True
    assert cm.KugouClient._is_auth_failure({}, 401) is True


def test_client_checkin_transient_error_and_when_expiring(plugin_env):
    cm = plugin_env.client_mod
    client = cm.KugouClient(plugin_env.tmp_path / "data")
    client._auth["token"] = "tok"
    client._auth["userid"] = "1001"

    async def fake_vip_detail():
        return {
            "is_vip": True,
            "vip_type": "概念版 VIP",
            "expire_time": "2026-12-08 21:00:00",
            "expire_timestamp": int(datetime.now(cm._CN_TZ).timestamp()) + 88000,  # ~24.4h
            "last_checkin_date": "",
        }

    client.get_vip_detail = fake_vip_detail  # type: ignore[method-assign]

    # With jitter_minutes=60, 88000s < (86400 + 3600 + 3600 = 93600s), so it MUST NOT skip!
    calls = []

    async def fake_req_fail(method, path, **kwargs):
        calls.append(path)
        raise cm.KugouApiError("直连酷狗服务器超时", is_network_error=True)

    client._kugou_request = fake_req_fail  # type: ignore[method-assign]

    with pytest.raises(cm.KugouApiError):
        _run_inline(
            client.checkin_daily_vip(
                auto_upgrade=False, force=False, strategy="when_expiring", jitter_minutes=60
            )
        )

    assert "/youth/v1/recharge/receive_vip_listen_song" in calls
    # Transient error MUST NOT poison last_checkin_date!
    assert client.get_cached_vip()["last_checkin_date"] == ""
    assert client.get_cached_vip()["last_checkin_failed_at"] > 0


def test_client_refresh_token_and_clear_auth_guard(plugin_env):
    cm = plugin_env.client_mod
    c = plugin_env.crypto
    client = cm.KugouClient(plugin_env.tmp_path / "data")
    client._auth["token"] = "old_tok"
    client._auth["userid"] = "1001"
    client._auth["dfid"] = "dfid123"

    async def fake_req(method, path, **kwargs):
        if path == "/v5/login_by_token":
            # Recover temp_key from request? We can intercept via pk or monkeypatch login_aes_encrypt;
            # easier: verify payload structure and return secu_params encrypted with captured key.
            return {"status": 1, "data": {"token": "new_tok_123"}}
        return {"status": 1, "data": {}}

    client._kugou_request = fake_req  # type: ignore[method-assign]
    refreshed = _run_inline(client.refresh_token())
    assert refreshed is True
    assert client._auth["token"] == "new_tok_123"

    # Now test secu_params decryption path
    captured_key = {}
    orig_enc = cm.login_aes_encrypt

    def spy_enc(data, key=None, iv=None):
        tk, hx = orig_enc(data, key=key, iv=iv)
        if key is None:
            captured_key["k"] = tk
        return tk, hx

    cm.login_aes_encrypt = spy_enc
    try:
        async def fake_req_secu(method, path, **kwargs):
            _, secu_hex = orig_enc({"token": "secu_tok_999"}, key=None)
            # Re-encrypt using the captured temp_key (md5(tk), tk)
            tk = captured_key["k"]
            from cryptography.hazmat.primitives import padding as sym_padding
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

            padder = sym_padding.PKCS7(128).padder()
            padded = padder.update(b'{"token":"secu_tok_999"}') + padder.finalize()
            cipher = Cipher(
                algorithms.AES(c.md5_hex(tk).encode("utf-8")),
                modes.CBC(tk.encode("utf-8")),
            )
            enc = cipher.encryptor()
            secu_hex = (enc.update(padded) + enc.finalize()).hex()
            return {"status": 1, "data": {"secu_params": secu_hex}}

        client._kugou_request = fake_req_secu  # type: ignore[method-assign]
        assert _run_inline(client.refresh_token()) is True
        assert client._auth["token"] == "secu_tok_999"
    finally:
        cm.login_aes_encrypt = orig_enc

    # Generation guard: _save_auth(expected_gen=0) after clear_auth() must NOT resurrect token
    gen_before = client._auth_generation
    _run_inline(client.clear_auth())
    assert client.has_auth() is False
    _run_inline(client._save_auth(expected_gen=gen_before))
    reloaded = cm.KugouClient(plugin_env.tmp_path / "data")
    assert reloaded.has_auth() is False


def test_client_health_no_qr_and_song_url_downgrade(plugin_env):
    cm = plugin_env.client_mod
    client = cm.KugouClient(plugin_env.tmp_path / "data")
    client._auth["dfid"] = "dfid_ok"

    called_paths: list[str] = []

    class FakeResp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def read(self):
            return b"ok"

    class FakeSess:
        closed = False

        def get(self, url, **kwargs):
            called_paths.append(url)
            return FakeResp()

    client._session = FakeSess()  # type: ignore[assignment]
    health = _run_inline(client.check_health())
    assert health["online"] is True
    assert all("/v2/qrcode" not in u for u in called_paths)

    # Song URL downgrade: flac (sq_hash) -> 320 (hq_hash) -> 128 (song_hash)
    url_calls: list[tuple[str, str, int]] = []

    async def fake_url_req(method, path, **kwargs):
        p = kwargs["params"]
        url_calls.append((p["quality"], p["hash"], p["IsFreePart"]))
        if p["quality"] in ("flac", "320"):
            return {"status": 1, "data": {"url": []}}
        return {
            "status": 1,
            "data": {
                "url": ["https://cdn.example.com/song.mp3"],
                "timeLength": 240000,
                "priv_status": 8,
                "hash_offset": {"start_byte": 0},
                "extName": "mp3",
            },
        }

    client._kugou_request = fake_url_req  # type: ignore[method-assign]
    info = _run_inline(
        client.get_song_url(
            "BASE128",
            quality="flac",
            hq_hash="HQ320",
            sq_hash="SQFLAC",
        )
    )
    assert url_calls == [
        ("flac", "sqflac", 0),
        ("320", "hq320", 0),
        ("128", "base128", 0),
    ]
    assert info["quality"] == "128"
    # duration=240 > 65, so priv_status=8 / hash_offset MUST NOT false-positive as is_trial
    assert info["is_trial"] is False


# ------------------------------------------------------------------
# 3. audio_manager tests
# ------------------------------------------------------------------


def test_audio_manager_trial_isolation_and_container_sniff(plugin_env):
    am = plugin_env.audio_mod
    cm = plugin_env.client_mod
    client = cm.KugouClient(plugin_env.tmp_path / "data")
    mgr = am.AudioManager(plugin_env.tmp_path / "data", client)

    # Sniff M4A ftyp header -> must not write ID3!
    m4a_sample = plugin_env.tmp_path / "sample.bin"
    m4a_sample.write_bytes(b"\x00\x00\x00\x20ftypM4A \x00\x00\x00\x00")
    assert am._sniff_audio_ext(m4a_sample, "mp3") == "m4a"

    flac_sample = plugin_env.tmp_path / "sample.flac"
    flac_sample.write_bytes(b"fLaC\x00\x00\x00\x22")
    assert am._sniff_audio_ext(flac_sample, "mp3") == "flac"

    # Mock client + stream for a trial clip (expected_duration=240, actual_dur=45)
    async def fake_get_song_url(song_hash, **kwargs):
        return {
            "urls": ["https://cdn.example.com/trial.mp3"],
            "quality": "128",
            "file_size": 500000,
            "duration": 45,
            "ext": "mp3",
            "is_trial": True,
        }

    async def fake_stream(urls, dest_path):
        dest_path.write_bytes(b"ID3\x03\x00\x00\x00\x00\x00\x00\xff\xfb\x90\x00" + b"\x00" * 512)
        return dest_path.stat().st_size

    async def fake_cover(url):
        return None

    async def fake_lyrics(**kwargs):
        return ""

    client.get_song_url = fake_get_song_url  # type: ignore[method-assign]
    client.get_lyrics = fake_lyrics  # type: ignore[method-assign]
    mgr._stream_to_file = fake_stream  # type: ignore[method-assign]
    mgr._download_cover = fake_cover  # type: ignore[method-assign]

    res = _run_inline(
        mgr.get_or_download(
            {"hash": "TRIALHASH1", "title": "试听歌", "artist": "歌手", "duration": 240},
            preferred_quality="320",
        )
    )
    assert res.is_trial is True
    assert res.ephemeral is True
    assert res.audio_path.exists()
    # Permanent cache stats must NOT count ephemeral trial clips
    stats = _run_inline(mgr.get_cache_stats(500))
    assert stats["file_count"] == 0
    res.audio_path.unlink(missing_ok=True)


def test_audio_manager_rejects_html_and_skips_active_on_clear(plugin_env):
    am = plugin_env.audio_mod
    cm = plugin_env.client_mod
    client = cm.KugouClient(plugin_env.tmp_path / "data")
    mgr = am.AudioManager(plugin_env.tmp_path / "data", client)

    class BadHtmlResp:
        status = 200
        headers = {"Content-Type": "text/html; charset=utf-8"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class FakeSess:
        closed = False

        def get(self, url, **kwargs):
            return BadHtmlResp()

    client._session = FakeSess()  # type: ignore[assignment]
    dest = plugin_env.tmp_path / "bad.mp3"
    with pytest.raises(cm.KugouApiError):
        _run_inline(mgr._stream_to_file(["https://cdn.example.com/err"], dest))

    # Active key protection during clear_cache
    active_file = mgr.cache_dir / "ACTIVE123_320.mp3"
    idle_file = mgr.cache_dir / "IDLE456_320.mp3"
    active_file.write_bytes(b"active")
    idle_file.write_bytes(b"idle")
    mgr._active_keys.add("ACTIVE123")
    cleared = _run_inline(mgr.clear_cache())
    assert cleared["deleted_files"] == 1
    assert active_file.exists()
    assert not idle_file.exists()


# ------------------------------------------------------------------
# 4. playlist_store tests
# ------------------------------------------------------------------


def test_playlist_store_noise_filter_and_toggles(plugin_env):
    ps = plugin_env.store_mod
    cm = plugin_env.client_mod
    client = cm.KugouClient(plugin_env.tmp_path / "data")
    store = ps.PlaylistStore(plugin_env.tmp_path / "data", client)

    tracks = [
        {"title": "Still Alive", "album": "Portal"},
        {"title": "Discover", "album": "Discovery"},
        {"title": "晴天 (Live)", "album": ""},
        {"title": "晴天 DJ版", "album": ""},
        {"title": "晴天", "album": "叶惠美"},
    ]
    filtered = store._filter_noise(tracks, "晴天")
    titles = [t["title"] for t in filtered]
    assert "Still Alive" in titles
    assert "Discover" in titles
    assert "晴天" in titles
    assert "晴天 (Live)" not in titles
    assert "晴天 DJ版" not in titles

    # Populate playlists & test toggle_playlist / set_all_enabled / clear_all
    store._playlists = {
        "p1": {
            "id": "p1",
            "name": "开车歌单",
            "count": 2,
            "tracks": [
                {"hash": "H1", "title": "晴天", "artist": "周杰伦", "duration": 260},
                {"hash": "H2", "title": "七里香", "artist": "周杰伦", "duration": 290},
            ],
        },
        "p2": {
            "id": "p2",
            "name": "安静歌单",
            "count": 1,
            "tracks": [
                {"hash": "H3", "title": "夜曲", "artist": "周杰伦", "duration": 220},
            ],
        },
    }
    res = _run_inline(store.toggle_playlist("p1", True))
    assert res["enabled_count"] == 1

    # Random exclusion
    picked, pl_name = store.pick_random_track("s1", exclude_hashes={"H1"})
    assert picked is not None and picked["hash"] == "H2"
    assert pl_name == "开车歌单"

    all_on = _run_inline(store.set_all_enabled(True))
    assert all_on["enabled_count"] == 2

    _run_inline(store.clear_all())
    assert store.list_playlists_for_webui()["playlists"] == []


# ------------------------------------------------------------------
# 5. main plugin tests
# ------------------------------------------------------------------


def test_main_actions_logout_and_commands(plugin_env):
    pm = plugin_env.main_mod
    import astrbot.api.star as star_mod

    ctx = star_mod.Context()
    plugin = pm.KugouLitePlugin(ctx, config={"auto_vip_checkin": False})

    # Seed playlists and auth
    plugin.client._auth["token"] = "tok"
    plugin.client._auth["userid"] = "1001"
    plugin.store._playlists = {
        "p1": {
            "id": "p1",
            "name": "测试歌单",
            "count": 1,
            "tracks": [{"hash": "DEAD_PL", "title": "测试歌", "artist": "歌手", "duration": 200}],
        }
    }
    plugin.store._enabled_playlist_ids = ["p1"]

    # Fake Telegram private admin event
    class FakeBot:
        async def send_chat_action(self, **kwargs):
            pass

        async def send_audio(self, **kwargs):
            self.last_audio = kwargs

    fake_bot = FakeBot()

    class FakeEvent:
        def __init__(self, text="/点歌 测试歌"):
            self.message_str = text
            self.unified_msg_origin = "telegram:Private:123456"
            self.bot = fake_bot
            self.stopped = False
            self.replies: list[str] = []

        def get_platform_name(self):
            return "telegram"

        def is_private_chat(self):
            return True

        def is_admin(self):
            return True

        def get_sender_id(self):
            return "123456"

        def stop_event(self):
            self.stopped = True

        def plain_result(self, text):
            return text

        def chain_result(self, chain):
            return chain

        async def send(self, msg):
            pass

    # Tier 1 playlist dead track falls back to Tier 2 global search!
    async def fake_search_songs(q, **kwargs):
        return [{"hash": "LIVE_GLOBAL", "title": "测试歌", "artist": "歌手", "duration": 200, "source": "全网搜索"}]

    plugin.client.search_songs = fake_search_songs  # type: ignore[method-assign]

    async def fake_get_or_download(track, **kwargs):
        if track["hash"] == "DEAD_PL":
            raise plugin_env.client_mod.KugouApiError("无版权")
        p = plugin.audio_mgr.cache_dir / f"{track['hash']}_320.mp3"
        p.write_bytes(b"ID3fake")
        return plugin_env.audio_mod.AudioResult(
            audio_path=p,
            thumb_path=None,
            title=track["title"],
            artist=track["artist"],
            album="",
            duration=200,
            is_trial=False,
            source=track.get("source", "全网搜索"),
            song_hash=track["hash"],
            ext="mp3",
            ephemeral=False,
        )

    plugin.audio_mgr.get_or_download = fake_get_or_download  # type: ignore[method-assign]

    ev = FakeEvent("/点歌 测试歌")

    async def _collect_cmd_play():
        out = []
        async for item in plugin.cmd_play(ev):
            out.append(item)
        return out

    replies = _run_inline(_collect_cmd_play())
    assert replies == []
    assert ev.stopped is True
    assert plugin.client.get_admin_umo() == "telegram:Private:123456"
    assert plugin.store.get_last_played_track(ev.unified_msg_origin)["hash"] == "LIVE_GLOBAL"

    # Logout clears both auth AND playlists (while preserving admin_notify_umo)
    _run_inline(plugin.api_auth_logout())
    assert plugin.client.has_auth() is False
    assert plugin.store.list_playlists_for_webui()["playlists"] == []
    assert plugin.client.get_admin_umo() == "telegram:Private:123456"


def test_main_random_retry_switch_and_scheduler(plugin_env):
    pm = plugin_env.main_mod
    import astrbot.api.star as star_mod

    ctx = star_mod.Context()
    plugin = pm.KugouLitePlugin(ctx, config={"auto_vip_checkin": True, "vip_checkin_time": "00:00"})
    plugin.client._auth["token"] = "tok"
    plugin.client._auth["userid"] = "1001"
    plugin.store._playlists = {
        "p1": {
            "id": "p1",
            "name": "随机测试",
            "count": 2,
            "tracks": [
                {"hash": "BAD_RND", "title": "坏歌", "artist": "A", "duration": 200},
                {"hash": "GOOD_RND", "title": "好歌", "artist": "B", "duration": 200},
            ],
        }
    }
    plugin.store._enabled_playlist_ids = ["p1"]

    class FakeBot:
        async def send_chat_action(self, **kwargs):
            pass

        async def send_audio(self, **kwargs):
            pass

    class FakeEvent:
        unified_msg_origin = "telegram:Private:999"
        bot = FakeBot()

        def get_platform_name(self):
            return "telegram"

        def is_private_chat(self):
            return True

        def is_admin(self):
            return True

        def get_sender_id(self):
            return "999"

        def plain_result(self, text):
            return text

        def chain_result(self, chain):
            return chain

    async def fake_get_or_download(track, **kwargs):
        if track["hash"] == "BAD_RND":
            raise plugin_env.client_mod.KugouApiError("无版权")
        p = plugin.audio_mgr.cache_dir / f"{track['hash']}_320.mp3"
        p.write_bytes(b"ID3fake")
        return plugin_env.audio_mod.AudioResult(
            audio_path=p,
            thumb_path=None,
            title=track["title"],
            artist=track["artist"],
            album="",
            duration=200,
            is_trial=False,
            source=track.get("source", "全网搜索"),
            song_hash=track["hash"],
            ext="mp3",
            ephemeral=False,
        )

    plugin.audio_mgr.get_or_download = fake_get_or_download  # type: ignore[method-assign]

    ev = FakeEvent()
    msg = _run_inline(plugin._action_random(ev, "随机测试"))
    assert "好歌" in msg

    # switch_version after random should search global alternatives for "好歌 B"
    async def fake_search_songs(q, **kwargs):
        return [
            {"hash": "GOOD_RND", "title": "好歌", "artist": "B", "duration": 200},
            {"hash": "ALT_RND", "title": "好歌 (吉他版)", "artist": "B", "duration": 210},
        ]

    plugin.client.search_songs = fake_search_songs  # type: ignore[method-assign]
    sw_msg = _run_inline(plugin._action_switch_version(ev))
    assert "已切换并发送" in sw_msg

    # Post-login catchup schedules check-in in ~10s when today > base_time and not checked in
    plugin._next_checkin_dt = None
    plugin._trigger_post_login_catchup()
    assert plugin._next_checkin_dt is not None

    # Transient failure in _run_auto_vip_check returns "retry"
    async def fake_refresh(**kwargs):
        return False

    async def fake_checkin(**kwargs):
        raise plugin_env.client_mod.KugouApiError("超时", is_network_error=True)

    plugin.client.maybe_refresh_token = fake_refresh  # type: ignore[method-assign]
    plugin.client.checkin_daily_vip = fake_checkin  # type: ignore[method-assign]
    assert _run_inline(plugin._run_auto_vip_check()) == "retry"
    assert plugin._checkin_retry_count == 1
