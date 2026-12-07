from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import secrets
import string
import zlib
from typing import Any

import qrcode
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

LITE_APPID = 3116
LITE_CLIENTVER = 11440
SRCAPPID = 2919

ANDROID_LITE_SALT = "LnT6xpN3khm36zse0QzvmgTZ3waWdRSA"
WEB_SALT = "NVPh5oo715z5DIWAeQlhMDsWXXQV4hwt"
SIGN_KEY_LITE_SALT = "185672dd44712f60bb1736df5a377e82"
LOGIN_LITE_AES_KEY = "90b8382a1bb4ccdcf063102053fd75b8"
LOGIN_LITE_AES_IV = "f063102053fd75b8"
_KRC_XOR_KEY = bytes([64, 71, 97, 119, 94, 50, 116, 71, 81, 54, 49, 45, 206, 210, 110, 105])
_KRC_LINE_RE = re.compile(r"^\[(\d+),(\d+)\](.*)$")
_KRC_WORD_TAG_RE = re.compile(r"<[^>]*>")
_KRC_STRIP_META_RE = re.compile(r"^\[(id|hash|sign|total|offset|language):.*\]$", re.IGNORECASE)

PUBLIC_LITE_RSA_PEM = (
    "-----BEGIN PUBLIC KEY-----\n"
    "MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDECi0Np2UR87scwrvTr72L6oO0"
    "1rBbbBPriSDFPxr3Z5syug0O24QyQO8bg27+0+4kBzTBTBOZ/WWU0WryL1JSXRTX"
    "LgFVxtzIY41Pe7lPOgsfTCn5kZcvKhYKJesKnnJDNr5/abvTGf+rHG3YRwsCHcQ0"
    "8/q6ifSioBszvb3QiwIDAQAB\n"
    "-----END PUBLIC KEY-----"
)

_LITE_PUBLIC_KEY = serialization.load_pem_public_key(
    PUBLIC_LITE_RSA_PEM.encode("ascii")
)
_ALNUM_LOWER = string.ascii_lowercase + string.digits
_ALNUM_ALL = string.ascii_letters + string.digits


def md5_hex(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.md5(raw).hexdigest()


def random_alnum(length: int, lower: bool = True) -> str:
    alphabet = _ALNUM_LOWER if lower else _ALNUM_ALL
    return "".join(secrets.choice(alphabet) for _ in range(length))


def generate_guid() -> str:
    def seg(n: int) -> str:
        return "".join(secrets.choice("0123456789abcdef") for _ in range(n))

    return f"{seg(8)}-{seg(4)}-{seg(4)}-{seg(4)}-{seg(12)}"


def calculate_mid(guid: str) -> str:
    return str(int(md5_hex(guid), 16))


def _to_bytes(data: dict[str, Any] | str | bytes) -> bytes:
    if isinstance(data, bytes):
        return data
    if isinstance(data, str):
        return data.encode("utf-8")
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def signature_web_params(params: dict[str, Any], body: str = "") -> str:
    parts = sorted(f"{k}={params[k]}" for k in params)
    joined = "".join(parts)
    return md5_hex(f"{WEB_SALT}{joined}{body or ''}{WEB_SALT}")


def signature_android_params(
    params: dict[str, Any], body: str | bytes = ""
) -> str:
    items = []
    for k in sorted(params.keys()):
        v = params[k]
        if isinstance(v, (dict, list)):
            v_str = json.dumps(v, ensure_ascii=False, separators=(",", ":"))
        else:
            v_str = str(v)
        items.append(f"{k}={v_str}")
    params_str = "".join(items)

    h = hashlib.md5()
    h.update(ANDROID_LITE_SALT.encode("utf-8"))
    h.update(params_str.encode("utf-8"))
    if isinstance(body, bytes):
        h.update(body)
    elif body:
        h.update(str(body).encode("utf-8"))
    h.update(ANDROID_LITE_SALT.encode("utf-8"))
    return h.hexdigest()


def sign_key(
    song_hash: str,
    mid: str,
    userid: int | str = 0,
    appid: int = LITE_APPID,
) -> str:
    uid = userid if userid else 0
    return md5_hex(f"{song_hash}{SIGN_KEY_LITE_SALT}{appid}{mid}{uid}")


def rsa_encrypt_raw(data: dict[str, Any] | str | bytes) -> str:
    """Zero-right-padded raw RSA matching KuGouMusicApi cryptoRSAEncrypt."""
    raw = _to_bytes(data)
    pub_nums = _LITE_PUBLIC_KEY.public_numbers()
    key_len = (pub_nums.n.bit_length() + 7) // 8
    if len(raw) > key_len:
        raise ValueError("Data length exceeds RSA key size")
    padded = raw.ljust(key_len, b"\x00")
    m = int.from_bytes(padded, "big")
    c = pow(m, pub_nums.e, pub_nums.n)
    return f"{c:0{key_len * 2}x}"


def rsa_encrypt_pkcs1(data: dict[str, Any] | str | bytes) -> str:
    """RSAES-PKCS1-v1_5 matching KuGouMusicApi rsaEncrypt2."""
    raw = _to_bytes(data)
    encrypted = _LITE_PUBLIC_KEY.encrypt(raw, asym_padding.PKCS1v15())
    return encrypted.hex()


def playlist_aes_encrypt(data: dict[str, Any] | str) -> tuple[str, str]:
    key = random_alnum(6, lower=True)
    digest = md5_hex(key)
    aes_key = digest[:16].encode("utf-8")
    iv = digest[16:32].encode("utf-8")

    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(_to_bytes(data)) + padder.finalize()
    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv))
    encryptor = cipher.encryptor()
    encrypted = encryptor.update(padded) + encryptor.finalize()
    return key, base64.b64encode(encrypted).decode("ascii")


def playlist_aes_decrypt(cipher_data: bytes | str, key: str) -> Any:
    raw_cipher = (
        cipher_data
        if isinstance(cipher_data, bytes)
        else base64.b64decode(cipher_data)
    )
    digest = md5_hex(key)
    aes_key = digest[:16].encode("utf-8")
    iv = digest[16:32].encode("utf-8")

    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    padded = decryptor.update(raw_cipher) + decryptor.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    plain = unpadder.update(padded) + unpadder.finalize()
    text = plain.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def login_aes_encrypt(
    data: dict[str, Any] | str,
    key: str | None = None,
    iv: str | None = None,
) -> tuple[str, str]:
    """AES-256-CBC hex encryption matching KuGouMusicApi cryptoAesEncrypt for login endpoints."""
    if key is None:
        temp_key = random_alnum(16, lower=True)
        aes_key = md5_hex(temp_key).encode("utf-8")
        aes_iv = temp_key.encode("utf-8")
    else:
        temp_key = key
        aes_key = key.encode("utf-8")
        aes_iv = (iv or key[-16:]).encode("utf-8")

    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(_to_bytes(data)) + padder.finalize()
    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(aes_iv))
    encryptor = cipher.encryptor()
    encrypted = encryptor.update(padded) + encryptor.finalize()
    return temp_key, encrypted.hex()


def login_aes_decrypt(cipher_hex: str, temp_key: str) -> Any:
    """AES-256-CBC hex decryption matching KuGouMusicApi cryptoAesDecrypt."""
    raw_cipher = bytes.fromhex(cipher_hex)
    aes_key = md5_hex(temp_key).encode("utf-8")
    aes_iv = temp_key.encode("utf-8")

    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(aes_iv))
    decryptor = cipher.decryptor()
    padded = decryptor.update(raw_cipher) + decryptor.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    plain = unpadder.update(padded) + unpadder.finalize()
    text = plain.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def decode_krc(b64_content: str) -> str:
    """Decode base64-encoded KuGou KRC lyrics (4-byte header + XOR + zlib)."""
    if not b64_content:
        return ""
    raw = base64.b64decode(b64_content)
    if len(raw) <= 4:
        return ""
    payload = bytearray(raw[4:])
    key_len = len(_KRC_XOR_KEY)
    for idx in range(len(payload)):
        payload[idx] ^= _KRC_XOR_KEY[idx % key_len]
    decompressed = zlib.decompress(bytes(payload))
    return decompressed.decode("utf-8", errors="replace")


def krc_to_lrc(krc_text: str) -> str:
    """Convert KRC lyric text into standard [MM:SS.xx] LRC format."""
    if not krc_text:
        return ""
    lines: list[str] = []
    for raw_line in krc_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _KRC_LINE_RE.match(line)
        if match:
            start_ms = int(match.group(1))
            body = _KRC_WORD_TAG_RE.sub("", match.group(3)).strip()
            total_cs = start_ms // 10
            mins, rem_cs = divmod(total_cs, 6000)
            secs, cs = divmod(rem_cs, 100)
            lines.append(f"[{mins:02d}:{secs:02d}.{cs:02d}]{body}")
        elif not _KRC_STRIP_META_RE.match(line):
            lines.append(line)
    return "\n".join(lines).strip()


def render_qr_data_uri(url: str) -> str:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}"
