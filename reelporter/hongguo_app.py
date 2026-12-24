"""Hongguo App API channel.

The web channel only exposes the first few episodes' media ids, so a guest
account can never download a full drama. The Hongguo app talks to
``api5-normal-sinfonline*.fqnovel.com`` instead, where the player detail
endpoint returns the complete episode list without any login state.

Every request carries four Android signatures (``X-Gorgon``, ``X-Argus``,
``X-Ladon`` plus a ticket timestamp), and the app registers an anonymous
device first.  This module reproduces that pipeline in pure Python.
"""

from __future__ import annotations

import base64
import hashlib
import json
import random
import re
import time
import urllib.parse
import uuid
from typing import Any

import requests
from Crypto.Cipher import AES

APP_BASE = "https://api5-normal-sinfonlineb.fqnovel.com"
PLAYBACK_BASE = "https://api5-normal-sinfonlinea.fqnovel.com"
DEVICE_REGISTER_URL = "https://log.snssdk.com/service/2/device_register/"

APP_VERSION_CODE = "74532"
APP_VERSION_NAME = "7.4.5.32"
APP_USER_AGENT = (
    "com.phoenix.read/" + APP_VERSION_CODE + " (Linux; U; Android 16; zh_CN; "
    "25053RT47C; Build/BP2A.250605.031.A3; Cronet/TTNetVersion:04657795 "
    "2026-01-23 QuicVersion:c67e9834 2025-09-08)"
)
PLAYER_USER_AGENT = (
    "com.phoenix.read/" + APP_VERSION_CODE + " (Linux; U; Android 12; "
    "zh_CN_#Hans; PGT-AN10; Build/V417IR;tt-ok/3.12.13.20)"
)

VIDEO_DETAIL_PATH = "/novel/player/video_detail/v1/"
VIDEO_MODEL_PATH = "/novel/player/multi_video_model/player/v1"
VIDEO_TAB_PATH = "/reading/bookapi/video_tab/multi_video_model/v1/"

MEDIA_REFERER = "https://novel.snssdk.com/"

MASK64 = (1 << 64) - 1

# Android signature seeds, taken verbatim from the shipped app module.
_GORGON_KEY = [
    0x44, 0xB9, 0xB9, 0xD9, 0xA4, 0xAE, 0xF9, 0xFC, 0xA4, 0x93,
    0xAA, 0x75, 0x7C, 0xA3, 0xC2, 0xC4, 0xA4, 0x96, 0x93, 0x8F,
]
_ARGUS_KEY = bytes.fromhex(
    "ac1adaae95a7af94a5114ab3b3a97dd80050aa0a39314c40528caec95256c28c"
)


class HongguoAppError(Exception):
    def __init__(self, message: str, code: str = "hongguo_app_failed"):
        super().__init__(message)
        self.message = message
        self.code = code


# ---------------------------------------------------------------- byte helpers


def _md5(data: bytes) -> bytes:
    return hashlib.md5(data).digest()


def _u32le(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset:offset + 4], "little", signed=False)


def _rotl32(value: int, bits: int) -> int:
    bits &= 31
    if bits == 0:
        return value & 0xFFFFFFFF
    value &= 0xFFFFFFFF
    return ((value << bits) | (value >> (32 - bits))) & 0xFFFFFFFF


def _rotl64(value: int, bits: int) -> int:
    shift = ((bits % 64) + 64) % 64
    if shift == 0:
        return value & MASK64
    value &= MASK64
    return ((value << shift) | (value >> (64 - shift))) & MASK64


def _rotl8(value: int, bits: int) -> int:
    value &= 0xFF
    return ((value << bits) | (value >> (8 - bits))) & 0xFF


def _reverse8(value: int) -> int:
    out = 0
    for bit in range(8):
        out = ((out << 1) | ((value >> bit) & 1)) & 0xFF
    return out


def _pop_count(value: int) -> int:
    count = 0
    while value > 0:
        count += value & 1
        value >>= 1
    return count


def _read_u64(data: bytes, offset: int) -> int:
    return _u32le(data, offset) | (_u32le(data, offset + 4) << 32)


def _write_u64(buf: bytearray, offset: int, value: int) -> None:
    value &= MASK64
    buf[offset:offset + 8] = value.to_bytes(8, "little", signed=False)


def _pad16(data: bytes) -> bytearray:
    padding = 16 - (len(data) % 16)
    return bytearray(bytes(data) + bytes([padding]) * padding)


def _append_uvarint(out: bytearray, value: int) -> None:
    while value >= 128:
        out.append((value % 128) | 128)
        value //= 128
    out.append(value)


def _varint_field(out: bytearray, field: int, value: int) -> None:
    _append_uvarint(out, field * 8)
    _append_uvarint(out, value)


def _bytes_field(out: bytearray, field: int, value: bytes) -> None:
    _append_uvarint(out, field * 8 + 2)
    _append_uvarint(out, len(value))
    out.extend(value)


def _aes_cbc_encrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    return AES.new(key, AES.MODE_CBC, iv).encrypt(bytes(data))


def _aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    return AES.new(key, AES.MODE_CBC, iv).decrypt(bytes(data))


# ----------------------------------------------------------------------- SM3


_SM3_IV = [0x7380166F, 0x4914B2B9, 0x172442D7, 0xDA8A0600,
           0xA96F30BC, 0x163138AA, 0xE38DEE4D, 0xB0FB0E4E]


def sm3(data: bytes) -> bytes:
    data = bytes(data)
    length = len(data)
    blocks = (length + 9 + 63) // 64
    buf = bytearray(blocks * 64)
    buf[:length] = data
    buf[length] = 0x80
    bits = length * 8
    buf[-8:-4] = (bits >> 32).to_bytes(4, "big")
    buf[-4:] = (bits & 0xFFFFFFFF).to_bytes(4, "big")

    state = list(_SM3_IV)
    words = [0] * 68
    for offset in range(0, len(buf), 64):
        for index in range(16):
            at = offset + index * 4
            words[index] = int.from_bytes(buf[at:at + 4], "big")
        for index in range(16, 68):
            value = words[index - 16] ^ words[index - 9] ^ _rotl32(words[index - 3], 15)
            words[index] = (value ^ _rotl32(value, 15) ^ _rotl32(value, 23)
                            ^ _rotl32(words[index - 13], 7) ^ words[index - 6]) & 0xFFFFFFFF
        a, b, c, d, e, f, g, h = state
        for index in range(64):
            early = index < 16
            constant = 0x79CC4519 if early else 0x7A879D8A
            ff = a ^ b ^ c if early else (a & b) | (a & c) | (b & c)
            gg = e ^ f ^ g if early else (e & f) | (~e & g)
            rotated = _rotl32(a, 12)
            ss1 = _rotl32((rotated + e + _rotl32(constant, index)) & 0xFFFFFFFF, 7)
            tt1 = (ff + d + (ss1 ^ rotated) + (words[index] ^ words[index + 4])) & 0xFFFFFFFF
            tt2 = (gg + h + ss1 + words[index]) & 0xFFFFFFFF
            d, c, b = c, _rotl32(b, 9), a
            a = tt1
            h, g, f = g, _rotl32(f, 19), e
            e = (tt2 ^ _rotl32(tt2, 9) ^ _rotl32(tt2, 17)) & 0xFFFFFFFF
        for index, value in enumerate([a, b, c, d, e, f, g, h]):
            state[index] ^= value
    return b"".join(value.to_bytes(4, "big") for value in state)


# --------------------------------------------------------------------- Argus


_ARGUS_MATERIAL: dict[str, Any] | None = None


def _argus_setup() -> dict[str, Any]:
    global _ARGUS_MATERIAL
    if _ARGUS_MATERIAL is not None:
        return _ARGUS_MATERIAL
    derived = sm3(_ARGUS_KEY + bytes([0x3C, 0xCC, 0x56, 0x7B]) + _ARGUS_KEY)
    rounds = [_read_u64(derived, index * 8) for index in range(4)]
    for index in range(4, 72):
        mixed = _rotl64(rounds[index - 1], -3) ^ rounds[index - 3]
        mixed ^= _rotl64(mixed, -1)
        rounds.append(
            ((~rounds[index - 4] & MASK64) ^ mixed
             ^ ((0x3DC94C3A046D678B >> ((index - 4) % 62)) & 1) ^ 3) & MASK64
        )
    _ARGUS_MATERIAL = {
        "rounds": rounds,
        "aes_key": _md5(_ARGUS_KEY[:16]),
        "iv": _md5(_ARGUS_KEY[16:32]),
    }
    return _ARGUS_MATERIAL


def _argus_seal(message: bytes) -> str:
    material = _argus_setup()
    rounds = material["rounds"]
    data = _pad16(message)
    for offset in range(0, len(data), 16):
        left = _read_u64(data, offset)
        right = _read_u64(data, offset + 8)
        for key in rounds:
            nxt = (left ^ (_rotl64(right, 1) & _rotl64(right, 8)) ^ _rotl64(right, 2) ^ key) & MASK64
            left, right = right, nxt
        _write_u64(data, offset, left)
        _write_u64(data, offset + 8, right)
    xor8 = bytes([0xD0, 0x4F, 0xFD, 0xFF, 0xD0, 0x4F, 0xFD, 0xFF])
    for index in range(len(data)):
        data[index] ^= xor8[index % 8]
    reversed_bytes = bytes(reversed(bytes(xor8) + bytes(data)))
    container = _pad16(bytes([0xA6, 0xE7, 0x83, 0xEE, 0x70, 0x01, 0x10, 0x09, 0x18])
                       + reversed_bytes + bytes([0x56, 0x7B]))
    sealed = _aes_cbc_encrypt(material["aes_key"], material["iv"], container)
    return base64.b64encode(bytes([0x3C, 0xCC]) + sealed).decode("ascii")


def _player_argus(query: str, body: bytes | None, timestamp: int, device_id: str, nonce: bytes) -> str:
    body_hash = sm3(bytes(16)) if body is None else sm3(_md5(body))
    query_hash = sm3(query.encode())

    counters = bytearray()
    _varint_field(counters, 1, 1)
    _varint_field(counters, 2, 1)
    _varint_field(counters, 3, 1)
    _varint_field(counters, 7, 3348294860)

    environment = bytearray()
    _bytes_field(environment, 1, "25053RT47C".encode())
    _bytes_field(environment, 2, "16".encode())
    _bytes_field(environment, 3, "update_64".encode())
    _varint_field(environment, 4, 2147483648)

    message = bytearray()
    _varint_field(message, 1, 0x20200929 * 2)
    _varint_field(message, 2, 2)
    _varint_field(message, 3, _u32le(nonce, 6) & 0x7FFFFFFF)
    _bytes_field(message, 4, "8662".encode())
    _bytes_field(message, 5, device_id.encode())
    _bytes_field(message, 6, "1611921764".encode())
    _bytes_field(message, 7, APP_VERSION_NAME.encode())
    _bytes_field(message, 8, "v04.07.01-ml-android".encode())
    _varint_field(message, 9, 135135744)
    _bytes_field(message, 10, bytes(8))
    _varint_field(message, 11, 0)
    _varint_field(message, 12, timestamp * 2)
    _bytes_field(message, 13, body_hash[:6])
    _bytes_field(message, 14, query_hash[:6])
    _bytes_field(message, 15, bytes(counters))
    _bytes_field(message, 16, b"")
    _bytes_field(message, 20, "none".encode())
    _varint_field(message, 21, 738)
    _bytes_field(message, 23, bytes(environment))
    _varint_field(message, 25, 2)
    return _argus_seal(bytes(message))


def _ladon(aid: str, timestamp: int, prefix: bytes, suffix: str) -> str:
    digest = hashlib.md5(bytes(prefix) + aid.encode()).hexdigest().encode()
    left = _read_u64(digest, 0)
    right = _read_u64(digest, 8)
    queue = [_read_u64(digest, 16), _read_u64(digest, 24)]
    keys = []
    for index in range(34):
        keys.append(left)
        mixed = ((_rotl64(right, -8) + left) & MASK64) ^ index
        queue.append(mixed)
        left = (mixed ^ _rotl64(left, 3)) & MASK64
        right = queue.pop(0)
    data = _pad16(f"{timestamp}-1611921764-{suffix}".encode())
    for offset in range(0, len(data), 16):
        block_left = _read_u64(data, offset)
        block_right = _read_u64(data, offset + 8)
        for key in keys:
            block_right = (key ^ ((block_left + _rotl64(block_right, -8)) & MASK64)) & MASK64
            block_left = (block_right ^ _rotl64(block_left, 3)) & MASK64
        _write_u64(data, offset, block_left)
        _write_u64(data, offset + 8, block_right)
    return base64.b64encode(bytes(prefix) + bytes(data)).decode("ascii")


def _sign_player(raw_query: str, body: bytes | None, aid: str, device_id: str,
                 now_ms: int, nonce: bytes) -> dict[str, str]:
    stamp = (now_ms // 1000) & 0xFFFFFFFF
    headers: dict[str, str] = {}
    query_hash = _md5(raw_query.encode())

    payload = [0] * 20
    payload[0:4] = list(query_hash[:4])
    if body is not None:
        body_hash = _md5(body)
        payload[4:8] = list(body_hash[:4])
        headers["X-SS-STUB"] = body_hash.hex().upper()
    for index, value in enumerate([0, 6, 11, 28]):
        payload[12 + index] = value
    payload[16:20] = list(stamp.to_bytes(4, "big"))

    for index in range(20):
        payload[index] ^= _GORGON_KEY[index]
    for index in range(20):
        mixed = _rotl8(payload[index], 4) ^ payload[(index + 1) % 20]
        payload[index] = _reverse8(mixed) ^ 0xFF ^ 20

    headers["X-Khronos"] = str(stamp)
    headers["X-Gorgon"] = bytes([0x84, 0x04, 0x40, 0x1C, 0, 0] + payload).hex()
    headers["X-SS-Req-Ticket"] = str(now_ms)
    headers["X-Argus"] = _player_argus(raw_query, body, stamp, device_id, nonce)
    headers["X-Ladon"] = _ladon(aid, stamp, nonce[2:6], aid)
    return headers


# ------------------------------------------------------------- query assembly


def _query_escape(text: str) -> str:
    safe = "-_.!~*'()"
    escaped = requests.utils.quote(str(text), safe=safe)
    for char, code in (("!", "%21"), ("'", "%27"), ("(", "%28"), (")", "%29"), ("*", "%2A")):
        escaped = escaped.replace(char, code)
    return escaped.replace("%20", "+")


def _encode_query(params: dict[str, str]) -> str:
    return "&".join(_query_escape(key) + "=" + _query_escape(params[key]) for key in sorted(params))


def _random_hex(size: int) -> str:
    return bytes(random.getrandbits(8) for _ in range(size)).hex()


def _uuid_like() -> str:
    return str(uuid.uuid4())


def _app_query(device_id: str, install_id: str) -> dict[str, str]:
    return {
        "aid": "8662", "app_name": "novelread", "version_code": APP_VERSION_CODE,
        "version_name": APP_VERSION_NAME, "manifest_version_code": APP_VERSION_CODE,
        "update_version_code": APP_VERSION_CODE, "channel": "update_64",
        "device_platform": "android", "os": "android", "ssmix": "a", "device_type": "25053RT47C",
        "device_brand": "Redmi", "language": "zh", "os_api": "36", "os_version": "16",
        "resolution": "1280*2772", "dpi": "520", "ac": "wifi",
        "device_id": device_id, "iid": install_id,
    }


def _playback_query(device_id: str, install_id: str) -> dict[str, str]:
    return {
        "aid": "8662", "app_name": "novelread", "version_code": APP_VERSION_CODE,
        "version_name": APP_VERSION_NAME, "manifest_version_code": APP_VERSION_CODE,
        "channel": "vivo_8662_64", "device_platform": "android", "device_type": "PGT-AN10",
        "os_version": "12", "update_version_code": APP_VERSION_CODE,
        "iid": install_id, "cdid": _uuid_like(), "device_id": device_id,
    }


# ------------------------------------------------------------ device identity


class HongguoAppSession:
    """Anonymous Android device + signed request helper."""

    def __init__(self, options=None) -> None:
        self.device_id = ""
        self.install_id = ""
        self.cdid = _uuid_like()
        self.session = requests.Session()
        proxy = str(getattr(options, "proxy", "") or "").strip()
        if proxy:
            self.session.proxies = {"http": proxy, "https": proxy}

    @property
    def registered(self) -> bool:
        return bool(self.device_id and self.install_id)

    def register(self, force: bool = False) -> None:
        if self.registered and not force:
            return
        header = {
            "display_name": "红果免费短剧", "aid": 8662, "app_version": APP_VERSION_NAME,
            "version_code": int(APP_VERSION_CODE), "manifest_version_code": int(APP_VERSION_CODE),
            "update_version_code": int(APP_VERSION_CODE), "channel": "update_64",
            "package": "com.phoenix.read", "app_language": "zh", "os": "Android",
            "os_version": "16", "os_api": 36, "device_model": "25053RT47C",
            "device_brand": "Redmi", "device_manufacturer": "Xiaomi", "cpu_abi": "arm64-v8a",
            "density_dpi": 520, "display_density": "xxhdpi", "resolution": "2772x1280",
            "language": "zh", "timezone": 8, "access": "wifi", "openudid": _random_hex(8),
            "clientudid": _uuid_like(), "cdid": self.cdid, "region": "CN",
            "tz_name": "Asia/Shanghai", "tz_offset": 28800, "sim_region": "cn",
            "device_platform": "android", "not_request_sender": 0, "is_system_app": 0,
            "sdk_flavor": "china", "rom": "OS2.0", "rom_version": "BP2A.250605.031.A3",
        }
        body = json.dumps({"magic_tag": "ss_app_log", "header": header,
                           "_gen_time": int(time.time() * 1000)}, separators=(",", ":"))
        query = _app_query("", "")
        query.pop("device_id", None)
        query.pop("iid", None)
        query["req_id"] = _uuid_like()
        query["_rticket"] = str(int(time.time() * 1000))
        try:
            response = self.session.post(
                DEVICE_REGISTER_URL + "?" + _encode_query(query),
                data=body.encode(),
                headers={"User-Agent": APP_USER_AGENT, "Accept": "application/json",
                         "Content-Type": "application/json; charset=utf-8"},
                timeout=20, allow_redirects=True,
            )
        except requests.RequestException as exc:
            raise HongguoAppError(f"红果设备注册请求失败：{exc}") from exc
        if response.status_code != 200:
            raise HongguoAppError(f"红果设备注册 HTTP {response.status_code}", "hongguo_register")
        try:
            data = response.json()
        except ValueError as exc:
            raise HongguoAppError("红果设备注册未返回接口数据", "hongguo_register") from exc
        device_id = str(data.get("device_id_str") or data.get("device_id") or "")
        install_id = str(data.get("install_id_str") or data.get("install_id") or "")
        if not device_id.isdigit() or not install_id.isdigit() or device_id == "0" or install_id == "0":
            raise HongguoAppError("红果设备注册未返回设备号", "hongguo_register")
        self.device_id = device_id
        self.install_id = install_id

    # ---------------------------------------------------------------- request

    def request(self, method: str, path: str, extra: dict[str, str] | None = None,
                payload: dict[str, Any] | None = None, playback: bool = False,
                v5: bool = False) -> dict[str, Any]:
        if not self.registered:
            self.register()
        body = None if payload is None else json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
        base = PLAYBACK_BASE if playback else APP_BASE
        address = base + path
        query = dict(_playback_query(self.device_id, self.install_id) if playback
                     else _app_query(self.device_id, self.install_id))
        if extra:
            query.update(extra)
        now_ms = int(time.time() * 1000)
        query["_rticket"] = str(now_ms)
        if playback or v5:
            url, headers = sign_playback_v5(address, query, body, now_ms)
            headers.setdefault("User-Agent", PLAYER_USER_AGENT)
            headers.setdefault("Accept", "application/json")
            if body is not None:
                headers["Content-Type"] = "application/json; charset=utf-8"
        else:
            raw_query = _encode_query(query)
            nonce = bytes(random.getrandbits(8) for _ in range(11))
            headers = {
                "User-Agent": APP_USER_AGENT,
                "Accept": "application/json",
                "X-XS-From-Web": "0",
                "Sdk-Version": "2",
            }
            headers.update(_sign_player(raw_query, body, query["aid"], self.device_id, now_ms, nonce))
            if body is not None:
                headers["Content-Type"] = "application/json; charset=utf-8"
            url = address + "?" + raw_query
        try:
            response = self.session.request(method, url, headers=headers, data=body,
                                            timeout=20, allow_redirects=True)
        except requests.RequestException as exc:
            raise HongguoAppError(f"红果 App 接口请求失败：{exc}") from exc
        if response.status_code != 200:
            raise HongguoAppError(f"红果 App 接口 HTTP {response.status_code}", "hongguo_app_http")
        if not response.content:
            raise HongguoAppError("红果 App 接口未返回有效数据", "hongguo_app_empty")
        try:
            result = response.json()
        except ValueError:
            raise HongguoAppError("红果 App 接口返回格式异常", "hongguo_app_json")
        if not isinstance(result, dict):
            raise HongguoAppError("红果 App 接口返回格式异常", "hongguo_app_json")
        code = str(result.get("code") or result.get("Code") or result.get("status_code") or "")
        if code and code != "0":
            raise HongguoAppError(f"红果 App 接口暂不可用（{code[:20]}）", "hongguo_app_code")
        return result


# --------------------------------------------------------------- app entities


def _map_string(row: Any, *keys: str) -> str:
    if not isinstance(row, dict):
        return ""
    for key in keys:
        value = row.get(key)
        if isinstance(value, str):
            text = value.strip()
            if text:
                return text
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
    return ""


def _any_list(value: Any) -> list:
    return value if isinstance(value, list) else []


def app_detail(session: HongguoAppSession, series_id: str) -> dict[str, Any]:
    """Ask the app player endpoint for the full episode list of a series."""
    if not str(series_id).isdigit():
        raise HongguoAppError("红果剧集 ID 无效", "hongguo_app_series")
    result = session.request("POST", VIDEO_DETAIL_PATH, None, {"series_id": str(series_id)})
    data = result.get("data")
    detail = data.get("video_data") if isinstance(data, dict) else None
    if not isinstance(detail, dict):
        raise HongguoAppError("红果 App 未返回剧集详情", "hongguo_app_detail")
    identifier = _map_string(detail, "series_id_str", "series_id")
    if identifier and identifier != str(series_id):
        raise HongguoAppError("红果 App 未返回所请求的剧集", "hongguo_app_detail")

    total = _map_string(detail, "episode_cnt")
    chapters: list[dict[str, Any]] = []
    display_cover = ""
    for video in _any_list(detail.get("video_list")):
        vid = _map_string(video, "vid")
        index = _map_string(video, "vid_index")
        if not index.isdigit() or int(index) < 1 or not vid.isdigit():
            raise HongguoAppError("红果 App 分集编号或视频 ID 无效", "hongguo_app_chapters")
        # series_cover 是 HEIC，浏览器渲染不了；每集的 cover 才是 JPEG，能直接用。
        episode_cover = _map_string(video, "cover", "episode_cover")
        if episode_cover and not display_cover:
            display_cover = episode_cover
        chapters.append({
            "index": int(index),
            "vid": vid,
            "vertical": bool(video.get("vertical")) if isinstance(video.get("vertical"), bool) else None,
            "cover": episode_cover or None,
        })
    chapters.sort(key=lambda item: item["index"])
    if not chapters:
        raise HongguoAppError("红果 App 未返回分集", "hongguo_app_chapters")
    for position, chapter in enumerate(chapters, start=1):
        if chapter["index"] != position:
            raise HongguoAppError("红果 App 分集列表不连续", "hongguo_app_chapters")

    return {
        "series_id": str(series_id),
        "title": _map_string(detail, "series_title", "series_name", "title") or str(series_id),
        "cover": display_cover or _map_string(detail, "series_cover", "cover_url", "cover") or None,
        "description": _map_string(detail, "series_intro", "intro", "abstract") or "",
        "total": int(total) if total.isdigit() else len(chapters),
        "episodes": chapters,
    }


# ------------------------------------------------------------ playback V5 sign

PLAY_URL_SALTS = [
    "4dd4c2e6b83162090e52b3c7a6733ba41cb2462b829ab58a196b39db57177524f"
    "49baf7f08e8d68d26a72e37c1a95a2f1f05a51892aef2949732b62a38aadd58"
]
_V5_MAGIC = bytes.fromhex("2d4b4fca49750d433fb5ae2c226dcc56")
_V5_SIGN_KEY = bytes.fromhex(
    "b23c2a470a20d105dc3f8c4438f8272ed46d6c89ffdcdedd5108698d26e9489d"
)
_V5_SBOX = bytes.fromhex(
    "53290fe9e51f316f90f74a7e034d367784ab49237cd0135cdc632c322fd3be0e2624a417ecd9151a7ff64f60730a87f9445ec6ada2f865d22b696c4188f24c0d"
    "f37b75510b939f6bc2fe6883e68bc8c722181ba0bdb08c9871b50c9a16b46eea8eed20ba4b8a14e0fcf1468dbbef05a93e5a9d7dcf06898635c1fd99f5de287a"
    "80c594daaab19b6279fbd75070cb52eb2555c456e39e7839853874e2f0013ac0b64742d8ca10e4b79c955de8b843ce4ed464a6a72ed508091c92e7b3eedd1e1d"
    "d12afac321618fa3d65f9167c982f43d66a53c6a1997585b346dbf9672ff37cdbc073b2dae11453304df00815476b2a13fccdb30b957a8acafe1274002485912"
    "38922563e36406d37a24100b7902a028044e218453c2a399199c9d13dc40c55ba67e502273850ebdc1a2e2188b8f2d9e3cb909b8c46a2a9f4a6dd93007eafa65"
    "b7b3a881aa908cc74f0ad76bbbb58617c37012ca05a469fd44e62eecf1e4272ce860c0ae5eadf99b20d8f0234174006f3f110d7657d01645d4eff8f71471cbfe"
    "1cb2f52648727bf3c9de55153e031b4d61757db63dbf7782eeafe9018a8891362fb14759ac32bab03b349aeb5a377c5156be4c8dfbe13a684bda39cf836697c8"
    "94545fe0f2491acea9fc6252f4ff1e0fe72bd2df6e67a7f635e5bcc6d1a5dd951d89960887a18eb40c785cdb1f80ed42299333ab98cdd67f316cd54346585dcc"
    "d759fb722789b08807cc0fda293f7e5e1819bb0353517020b31d3d00374952bea2c421e862040a9ec892a05b266b7a0d0cc316f483b81af39715657ffe32ad8d"
    "e0c13077646035236ee5363e5f900e9a7cf850a81cd9960b6df73317226f99eaa6fff15cec34acb98246639b918ab2851466a7cdfc4ad1b52c2ae95a58d3734e"
    "47ddd5b7560193f644ef9c408b7dee39b4d6aabf4de761e3252d4c7ba3843187745d55e6a5db05d42b45caed43c0c5d0b64bfa9d94a4a9d8f2f0e1a108dcfd28"
    "8fd2bc1fc7bd675412138169cb09249875ba3b68cfb11180afae104fc9789571c6dfce02413886796ae21e3c488cc21b9f423a066c2eabf98e2fdeeb5776e4f5"
    "d09a515ba58cbbab3e37b09fd4f6d9244df80512e84cd7956be301cf64f1429d58577cc241f3a2c655144f81aaf95a4e108da894b38970561ae9002619fbbac9"
    "1fa922ed202bfc62cb08e0de2a7f3631435f8b47c8a3c563b4db4071ce74c46da6fa696a9e282d1e825d663b93bfd56c48dce1884bb10fccea063929f746443f"
    "d830a4232e53da21a1f2d1bdfebc3a02c10a1b8ad31d04fd616590d272ac737e98eb33af60528716bee78ec0ee8699031177277d9cff32542c67caf5f4459168"
    "1335ae0e178f3409a7803db83892dde5b9b7f0c750e24aef077badd678a09b850b84ec1597e4963cb5e675df1c0d6fb618496ecd76c35c798325590c2fb27a5e"
)
_V5_HASH_TABLE = [
    0xEBB64FAF, 0x07AADCC2, 0xCF3187BF, 0xE01138FF, 0x6D0BFCFF, 0x5A30A3BE, 0xB41AD638, 0x34180EB8,
    0xF233EB6F, 0xB1A584CC, 0xCCC30DC7, 0x47D1DB51, 0xD55653DE, 0x70A84FA1, 0x57473C12, 0xF76F0288,
    0x2C077F0A, 0xDA0DCAD0, 0xFBB86F6C, 0xFDC4CF00, 0x688A020D, 0xE676C6A6, 0x8CD6338B, 0x1A3C8D0E,
    0xCCE8B06B, 0x6AD0ED0B, 0xA0522717, 0xDC71AC83, 0x2285DB71, 0xD5B4DDA6, 0x736F8650, 0x6560306C,
    0x617CE2A6, 0xE423417E, 0x0A40E143, 0x544E4032, 0x88DFFB2A, 0x716C1AE0, 0x4C467A88, 0x05B23BB3,
    0xE1D0B866, 0xBAA3DCB8, 0xAE3374D3, 0xC3381A50, 0x1702F75B, 0xFE6DA368, 0xF0B4CF48, 0x4E0FFBB8,
    0x72AAD10D, 0x26C53A3D, 0xF2BCE0F6, 0xB4557581, 0x4A257FDD, 0x8C3182A2, 0xAB0B3B86, 0x3D5DFB14,
    0x4F103634, 0xD37B52D7, 0x444EFF16, 0xEB0A33D1, 0x6CA86F6E, 0x00284BA7, 0x08387CFA, 0x5FB37586,
]

_V5_PROCESS_NONCE: str | None = None


def _u32(value: int) -> int:
    return value & 0xFFFFFFFF


def _asr32(value: int, bits: int) -> int:
    """Arithmetic right shift with JavaScript int32 semantics."""
    value = _u32(value)
    if value & 0x80000000:
        value -= 1 << 32
    return (value >> bits) & 0xFFFFFFFF


def _le32(value: int) -> bytes:
    return _u32(value).to_bytes(4, "little")


_V5_BOXES = [
    [[2, 0, 3, 1], [1, 3, 2, 0], [3, 2, 1, 0], [2, 3, 1, 0]],
    [
        [0, 9, 14, 15, 4, 13, 2, 7, 8, 1, 6, 3, 12, 5, 10, 11],
        [0, 9, 14, 11, 4, 13, 2, 3, 8, 1, 6, 15, 12, 5, 10, 7],
        [0, 9, 14, 3, 4, 13, 2, 15, 8, 1, 6, 11, 12, 5, 10, 7],
        [0, 9, 14, 15, 4, 13, 2, 3, 8, 1, 6, 11, 12, 5, 10, 7],
    ],
]
_V5_INITIAL_CARRIER = [0xBBB5DE72, 0xD4638D5B, 0x92A5F73B, 0x89F8A1C9]


def _v5_iv(query_hash: bytes, body_md5: bytes, ts: int) -> int:
    value = 0x20230928
    for data in (query_hash, body_md5, _le32(ts)):
        for index, byte in enumerate(data):
            if index & 1 == 0:
                value = _u32((value >> 4) ^ value ^ (value << 6) ^ byte)
            else:
                value = _u32(~(_u32(value >> 7) ^ value ^ _u32(byte | _u32(value << 12)))
                             & 0xFFFFFFFF)
                value = _u32(value & 0xFFFFFFFF)
    return value


def _v5_hash(query_hash: bytes, body_md5: bytes, ts: int) -> bytes:
    if len(query_hash) != 32 or len(body_md5) != 16:
        raise HongguoAppError("V5 hash 需要 32 字节 query 摘要与 16 字节 body 摘要", "hongguo_app_v5")
    if _v5_iv(query_hash, body_md5, ts) & 15 != 12:
        raise HongguoAppError("不支持的 V5 摘要分支", "hongguo_app_v5")

    iv = 0x9D4A97C2
    count = _u32(iv + ts)
    table = [_rotl32(value, -((count + 1) & 255)) for value in _V5_HASH_TABLE]
    shift = (count + 2) & 7
    padding = [_u32((value | (value << 8)) >> shift) & 0xFF for value in (0xFA, 0x45, 0x61, 0xD7)]

    data = (bytes(query_hash) + bytes(body_md5) + _le32(ts) + bytes(padding)
            + bytes([0, 0, 0, 0, 0, 0, 1, 0xA0]))
    words = [int.from_bytes(data[index:index + 4], "big") for index in range(0, len(data), 4)]
    for index in range(112):
        x = words[index + 1]
        y = words[index + 14]
        sigma = _rotl32(x, 14) ^ _rotl32(x, 25) ^ (x >> 3)
        tau = _rotl32(y, 13) ^ _rotl32(y, 15) ^ (y >> 10)
        words.append(_u32(words[index] + words[index + 9] + sigma + tau))

    initial = [_rotl32(value, -count) for value in
               (0x7ABA4FC8, 0x67166507, 0x6403FA00, 0x340F512F,
                984304912, 3005047866, 2874125293, 2152413264)]
    state = list(initial)
    for index in range(96):
        base = _u32(iv + index)
        choose = ((state[4] ^ state[0]) & state[1]) ^ state[4]
        sigma1 = _rotl32(state[1], 26) ^ _rotl32(state[1], 21) ^ _rotl32(state[1], 7)
        mixed = _u32(words[base & 127] + choose + sigma1 + table[base & 63] + state[6])
        sigma0 = _rotl32(state[3], 30) ^ _rotl32(state[3], 19) ^ _rotl32(state[3], 10)
        majority = (state[3] & state[5]) | ((state[3] | state[5]) & state[2])
        old = state[7]
        state.insert(0, state.pop())
        state[7] = _u32(sigma0 + majority + mixed)
        state[0] = _u32(old + mixed)

    digest = b"".join(_u32(state[index] + initial[index]).to_bytes(4, "big") for index in range(8))
    folded = bytes(digest[index] ^ digest[index + 16] for index in range(16))
    check = 0x20220420
    for index in range(12):
        even = index & 1 == 0
        temp = _u32((check >> (3 if even else 5)) ^ check)
        if even:
            check = _u32((folded[index] ^ _u32(check << 7)) ^ temp)
        else:
            check = _u32((~_u32(folded[index] | _u32(check << 11)) & 0xFFFFFFFF) ^ temp)
    return folded + _le32(_u32((_u32(check | 4) ^ 0x1000000) | 0x20))


def _v5_xt(value: int) -> int:
    return ((value << 1) ^ (0x1B if value & 128 else 0)) & 0xFF


def _v5_block(value: bytes, box: bytes, con: list[int], order: list[int],
              expanded: bytes, initial: int) -> bytes:
    rows = [list(value[index * 4:index * 4 + 4]) for index in range(4)]

    def add_con(offset: int) -> None:
        for i in range(4):
            for j in range(4):
                rows[i][j] ^= expanded[(offset + i) * 4 + con[j]]

    add_con(0)
    for round_index in (1, 2):
        for i in range(4):
            for j in range(4):
                rows[i][j] = box[rows[i][j]]
        before = [row[:] for row in rows]
        rows = [before[index][:] for index in con]
        flat = [byte for row in rows for byte in row]
        for index in range(16):
            rows[index // 4][index % 4] = flat[order[index]]
        if round_index == 1:
            rows = [[row[index] for index in con] for row in rows]
            for index in range(4):
                mixed = rows[0][index] ^ rows[1][index] ^ rows[2][index] ^ rows[3][index]
                first = rows[0][index]
                rows[0][index] ^= mixed ^ _v5_xt(rows[0][index] ^ rows[1][index])
                rows[1][index] ^= mixed ^ _v5_xt(rows[1][index] ^ rows[2][index])
                rows[2][index] ^= mixed ^ _v5_xt(rows[2][index] ^ rows[3][index])
                rows[3][index] ^= mixed ^ _v5_xt(rows[3][index] ^ first)
        add_con(round_index * 4)
    for i in range(4):
        for j in range(4):
            rows[i][j] ^= expanded[(4 + i) * 4 + j]
    return bytes(byte for row in rows for byte in row)


def _v5_carrier(key: bytes, iv: bytes, source: bytes, ts: int) -> bytes:
    if len(key) != 16 or len(iv) != 16 or len(source) < 248:
        raise HongguoAppError("V5 载体参数不合法", "hongguo_app_v5")
    variant = ts & 3
    box = _V5_SBOX[variant * 256:(variant + 1) * 256]
    con = _V5_BOXES[0][variant]
    order = _V5_BOXES[1][variant]
    initial = _V5_INITIAL_CARRIER[variant]
    initial_bytes = _le32(initial)

    expanded = bytearray(48)
    for index in range(16):
        expanded[index] = initial_bytes[index & 3] ^ key[index]
    rounds = 8
    for index in range(4, 12):
        at = 4 * (index - 1)
        a, b, c, d = expanded[at], expanded[at + 1], expanded[at + 2], expanded[at + 3]
        if index & 3 == 0:
            next_value = (_asr32(initial, rounds & 24) ^ box[b]) & 0xFF
            b, c, d, a = box[c], box[d], box[a], next_value
        rounds += 2
        expanded[at + 4] = a ^ expanded[at - 12]
        expanded[at + 5] = b ^ expanded[at - 11]
        expanded[at + 6] = c ^ expanded[at - 10]
        expanded[at + 7] = d ^ expanded[at - 9]

    wire = [6, 5, 3, 4, 2, 7, 1, 0]
    compact = [1, 7, 3, 6, 2, 0, 4, 5]
    plaintext = bytearray(32)
    for i in range(31):
        for j in range(8):
            plaintext[i] |= ((source[i * 8 + j] >> wire[j]) & 1) << compact[j]
    plaintext[31] = 1

    first_input = bytes(plaintext[index] ^ iv[index] for index in range(16))
    first_block = _v5_block(first_input, box, con, order, expanded, initial)
    second_input = bytes(plaintext[index + 16] ^ first_block[index] for index in range(16))
    key_bytes = first_block + _v5_block(second_input, box, con, order, expanded, initial)

    out = bytearray(bytes([key_bytes[31]]) + bytes(source))
    for i in range(31):
        for j in range(8):
            at = 1 + i * 8 + j
            clear = (~(1 << wire[j])) & 0xFF
            out[at] = (out[at] & clear) | (((key_bytes[i] >> compact[j]) & 1) << wire[j])
    return bytes(out)


def _v5_proto(fields: list) -> bytes:
    out = bytearray()
    for tag, value in fields:
        if isinstance(value, int) and not isinstance(value, bool):
            _varint_field(out, tag, -value * 2 - 1 if value < 0 else value * 2)
        else:
            payload = value.encode() if isinstance(value, str) else bytes(value)
            if payload:
                _bytes_field(out, tag, payload)
    return bytes(out)


def _v5_xmxor(data: bytes, key: bytes) -> bytes:
    encoded = bytearray(len(data))
    for index, byte in enumerate(data):
        at = (index * 4) & 28
        d0 = key[at]
        d1 = key[at + 1]
        mixed = _rotl8(byte, 4) + d0
        mixed = (~mixed & 0xFFFFFFFF) ^ d1
        mixed = _rotl8(mixed & 0xFF, 3)
        mixed = (mixed + d1) & 0xFF
        mixed ^= d0
        encoded[len(data) - index - 1] = (~mixed) & 0xFF

    last_index = len(encoded) - 1
    last = encoded[last_index] ^ encoded[last_index - 1]
    first = encoded[0]
    encoded[0] = ((~last) + first) & 0xFF
    encoded[1] = ((encoded[0] ^ encoded[last_index] ^ 254) + encoded[1]) & 0xFF
    encoded[2] = (encoded[2] + ((last - first) ^ _rotl8(encoded[1], 3) ^ 2)) & 0xFF
    for index in range(len(encoded) - 4):
        mixed = _rotl8(encoded[index + 2], 3) ^ encoded[index + 1] ^ (index + 3)
        encoded[index + 3] = ((~mixed) + encoded[index + 3]) & 0xFF
    encoded[last_index] ^= encoded[last_index - 1]
    total = sum(encoded[1:])
    encoded[0] = ((encoded[0] ^ encoded[1]) + total) & 0xFF
    return bytes(encoded)


def _v5_helios(ts: int) -> str:
    prefix = bytes(random.getrandbits(8) for _ in range(4))
    ascii_digest = hashlib.md5(prefix + "8662".encode()).hexdigest().encode()
    left = _read_u64(ascii_digest, 0)
    right = _read_u64(ascii_digest, 8)
    queue = [_read_u64(ascii_digest, 16), _read_u64(ascii_digest, 24)]
    keys = []
    for index in range(34):
        keys.append(left)
        mixed = ((_rotl64(right, -8) + left) & MASK64) ^ index
        queue.append(mixed)
        left = (mixed ^ _rotl64(left, 3)) & MASK64
        right = queue.pop(0)
    data = _pad16(f"{ts}-646637794-8662".encode())
    for offset in range(0, len(data), 16):
        a = _read_u64(data, offset)
        b = _read_u64(data, offset + 8)
        for key in keys:
            b = (key ^ ((a + _rotl64(b, -8)) & MASK64)) & MASK64
            a = (b ^ _rotl64(a, 3)) & MASK64
        _write_u64(data, offset, a)
        _write_u64(data, offset + 8, b)
    return base64.b64encode(prefix + bytes(data)).decode("ascii")


def _v5_medusa(query_hash: bytes, f13: bytes, ts: int, who: dict[str, str], now_ms: int) -> str:
    global _V5_PROCESS_NONCE
    if _V5_PROCESS_NONCE is None:
        raw = base64.b64encode(bytes(random.getrandbits(8) for _ in range(18)))
        _V5_PROCESS_NONCE = "A" + raw.decode("ascii").replace("+", "-").replace("/", "_").rstrip("=")
    started = now_ms
    nonce = _V5_PROCESS_NONCE
    flags = bytes(8)

    device_info = _v5_proto([
        (1, 1), (2, 2), (3, "8662"), (4, who["device_id"]), (5, nonce),
        (6, "!noperm!"), (12, "Asia/Shanghai,8"), (13, "zh_CN"), (22, who["os_version"]),
        (25, started), (30, who["device_type"]), (31, who["device_brand"]),
        (32, who["device_type"]), (34, who["device_brand"]),
    ])
    env = _v5_proto([
        (6, "v04.10.03.04-bugfix"), (8, who["channel"]), (12, device_info), (14, who["version_name"]),
    ])
    message = _v5_proto([
        (1, _V5_MAGIC), (2, 5), (3, int.from_bytes(bytes(random.getrandbits(8) for _ in range(4)), "little")),
        (4, "8662"), (5, who["device_id"]), (6, "646637794"), (7, who["version_name"]),
        (8, "v04.10.03-ml-android"), (9, 0x040A0300), (10, flags), (12, ts), (13, f13),
        (14, bytes(query_hash[:6]), ), (15, _v5_proto([(1, 1), (2, 1), (3, 1), (5, 1)])),
        (16, nonce), (17, ts), (20, "none"), (21, 312), (23, env),
        (24, '{"cmr":16777216,"cmr2":16777216,"un_h":11,"vpn":0,"kd":0,"dyn":"","do":1,"tk":true}'),
    ])
    seed_nonce = int.from_bytes(bytes(random.getrandbits(8) for _ in range(4)), "little")
    digest = sm3(_V5_SIGN_KEY + _le32(seed_nonce) + _V5_SIGN_KEY)
    high = (seed_nonce >> 16) & 0xFF
    seed = _le32(~(_u32((high << 11) | (seed_nonce >> 24)) ^ (high >> 5) ^ high))

    transformed = bytearray(flags + _v5_xmxor(message, digest))
    transformed.reverse()
    for index in range(len(transformed)):
        transformed[index] ^= seed[(~index) & 3]

    check = _u32(0x18000001 | ((query_hash[0] & 63) << 14) | ((f13[0] & 63) << 8))
    packed = (b"\xca" + bytes(random.getrandbits(8) for _ in range(4)) + _le32(check)
              + bytes(transformed) + bytes([high, (seed_nonce >> 24) & 0xFF]))
    encrypted = _v5_carrier(_md5(_V5_SIGN_KEY[:16]), _md5(_V5_SIGN_KEY[16:32]), packed, ts)
    prefix = _le32(5) + _V5_MAGIC
    stamp = _le32(ts)
    prefix = bytearray(prefix)
    for index in range(len(prefix)):
        prefix[index] ^= stamp[index & 3]
    return base64.b64encode(bytes(prefix) + bytes([seed_nonce & 0xFF, (seed_nonce >> 8) & 0xFF, 0, 1])
                            + encrypted).decode("ascii")


def _query_value(query: str, name: str) -> str:
    for part in query.split("&"):
        if not part:
            continue
        separator = part.find("=")
        if separator < 0:
            key, value = part, ""
        else:
            key, value = part[:separator], part[separator + 1:]
        if requests.utils.unquote(key.replace("+", " ")) == name:
            return requests.utils.unquote(value.replace("+", " "))
    return ""


def sign_playback_v5(base: str, values: dict[str, str], body: bytes | None,
                     now_ms: int) -> tuple[str, dict[str, str]]:
    ts = _asr32(now_ms // 1000, 0)
    body_md5 = _md5(body) if body is not None else bytes(16)
    params = dict(values)
    for offset in range(1024):
        params["_rticket"] = str(now_ms + offset)
        query = _encode_query(params)
        query_hash = sm3(query.encode())
        if _v5_iv(query_hash, body_md5, ts) & 15 != 12:
            continue
        who = {}
        for name in ("device_id", "version_name", "os_version", "device_type", "channel"):
            who[name] = _query_value(query, name)
            if who[name] == "":
                raise HongguoAppError(f"播放签名缺少设备字段：{name}", "hongguo_app_v5")
        who["device_brand"] = _query_value(query, "device_brand") or "HONOR"
        f13 = _v5_hash(query_hash, body_md5, ts)
        headers = {
            "X-Khronos": str(ts),
            "X-Helios": _v5_helios(ts),
            "X-Medusa": _v5_medusa(query_hash, f13, ts, who, now_ms),
        }
        if body is not None:
            headers["X-SS-STUB"] = body_md5.hex().upper()
            headers["Content-Type"] = "application/json; charset=utf-8"
        return base + "?" + query, headers
    raise HongguoAppError("无法在 1024 次 ticket 尝试内生成 V5 播放签名", "hongguo_app_v5")


def content_key(value: str) -> str:
    """Decode the obfuscated media key blob into a base64 AES-128 key."""
    text = str(value or "").strip()
    if len(text) > 1024:
        raise HongguoAppError("红果媒体密钥数据过长", "hongguo_app_key")
    try:
        raw = base64.b64decode(text, validate=True)
    except Exception as exc:
        raise HongguoAppError("红果媒体密钥编码无效", "hongguo_app_key") from exc
    if len(raw) < 3:
        raise HongguoAppError("红果媒体密钥编码无效", "hongguo_app_key")
    tag_length = (raw[0] ^ raw[1] ^ raw[2]) - 48
    content_length = len(raw) - tag_length - 1
    if tag_length < 1 or content_length < 33 or content_length >= len(raw):
        raise HongguoAppError("红果媒体密钥结构无效", "hongguo_app_key")
    seed = raw[len(raw) - tag_length - 2] ^ raw[len(raw) - tag_length - 1]
    tag = "".join(chr(raw[len(raw) - tag_length + index] ^ seed) for index in range(tag_length))
    if tag in ("app_v2", "web_v2"):
        raise HongguoAppError("红果媒体密钥版本暂不支持", "hongguo_app_key")

    decoded = []
    previous_even = 250
    previous_odd = 85
    for index in range(content_length):
        current = raw[1 + index]
        previous = previous_even
        if index % 2 == 0:
            previous_even = current
        else:
            previous = previous_odd
            previous_odd = current
        decoded.append(((previous ^ current) - 21 - _pop_count(index)) & 0xFF)
    padding_char = chr(decoded[0])
    try:
        padding = int(padding_char, 36) if padding_char.isalnum() else -1
    except ValueError:
        padding = -1
    if padding < 0 or content_length - padding - 1 != 32:
        raise HongguoAppError("红果媒体密钥内容无效", "hongguo_app_key")
    hex_text = "".join(chr(byte) for byte in decoded[1:33])
    if len(hex_text) != 32 or any(char not in "0123456789abcdefABCDEF" for char in hex_text):
        raise HongguoAppError("红果媒体密钥不是有效的 AES-128 密钥", "hongguo_app_key")
    return base64.b64encode(bytes.fromhex(hex_text)).decode("ascii")


# ------------------------------------------------------------------- media


def _decode_text(value: str) -> str | None:
    try:
        return base64.b64decode(str(value).replace("\r", "").replace("\n", ""),
                                validate=True).decode("utf-8").strip()
    except Exception:
        return None


def _http_address(raw: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(str(raw).strip())
    except ValueError:
        return False
    return (parsed.scheme in ("http", "https") and bool(parsed.hostname)
            and not parsed.username and not parsed.password)


def _decrypt_play_url(raw: bytes, seed: bytes, salt: str) -> str:
    try:
        digest = hashlib.sha512(hashlib.sha512(seed).digest() + bytes.fromhex(salt)).digest()
        plain = _aes_cbc_decrypt(digest[:16], digest[16:32], raw[4:])
    except Exception:
        return ""
    pad = plain[-1] if plain else 0
    if pad < 1 or pad > 16 or pad > len(plain):
        return ""
    if any(byte != pad for byte in plain[len(plain) - pad:]):
        return ""
    try:
        address = plain[:len(plain) - pad].decode("utf-8")
    except UnicodeDecodeError:
        return ""
    return address if re.match(r"^https?://\S+$", address) else ""


def _decode_play_url(encoded: str, seed: str) -> str:
    if not encoded or not seed:
        return encoded
    try:
        key = base64.b64decode(seed, validate=True)
        raw = base64.b64decode(encoded, validate=True)
    except Exception:
        return encoded
    if len(raw) < 20 or raw[0] != 0xA8 or raw[1] != 0x00 or (len(raw) - 4) % 16 != 0:
        return encoded
    for salt in PLAY_URL_SALTS:
        address = _decrypt_play_url(raw, key, salt)
        if address:
            return address
    raise HongguoAppError(f"红果备用线路编码版本 {raw[2] | (raw[3] << 8)} 暂不支持",
                          "hongguo_app_playurl")


def _media_addresses(info: Any) -> list[str]:
    addresses: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str):
            address = value.strip()
            if not address or len(address) > 8192:
                return
            if not _http_address(address):
                decoded = _decode_text(address)
                if decoded is None:
                    return
                address = decoded
            if _http_address(address) and address not in addresses:
                addresses.append(address)
        elif isinstance(value, list):
            for item in value:
                add(item)

    if isinstance(info, dict):
        for key in ("main_url", "backup_url", "backup_url_1", "backup_url_2", "backup_urls", "url_list"):
            add(info.get(key))
    return addresses


def _model_variants(model: dict[str, Any]) -> list[dict[str, Any]]:
    entries = model.get("video_list")
    if isinstance(entries, list):
        return [entry for entry in entries if isinstance(entry, dict)]
    if isinstance(entries, dict):
        return [entries[key] for key in sorted(entries) if isinstance(entries[key], dict)]
    return []


def _is_unsupported_variant(variant: dict[str, Any], meta: dict[str, Any]) -> bool:
    codec = _map_string(meta, "codec_type").lower()
    gear = _map_string(variant, "gear_des_key").lower()
    return codec == "bytevc2" or "bytevc2" in gear


def _variant_quality(meta: dict[str, Any]) -> int:
    height = _map_string(meta, "vheight")
    height_value = int(height) if height.isdigit() else 0
    match = re.search(r"[0-9]+", _map_string(meta, "definition"))
    definition = int(match.group(0)) if match else 0
    width = _map_string(meta, "vwidth")
    width_value = int(width) if width.isdigit() else 0
    if definition > 0:
        return definition
    if width_value > 0 and (height_value == 0 or width_value < height_value):
        return width_value
    return height_value


def _select_app_media(model: dict[str, Any]) -> dict[str, Any]:
    variants = _model_variants(model)
    raw_duration = _map_string(model, "video_duration", "duration")
    try:
        duration_ms = int(float(raw_duration) * 1000)
    except (TypeError, ValueError):
        duration_ms = 0

    key_error: Exception | None = None
    unsupported = 0
    unaddressed = 0
    choices: list[dict[str, Any]] = []
    for variant in variants:
        meta = variant.get("video_meta") if isinstance(variant.get("video_meta"), dict) else {}
        codec = _map_string(meta, "codec_type").lower()
        if _is_unsupported_variant(variant, meta):
            unsupported += 1
            continue
        addresses = _media_addresses(variant)
        if not addresses:
            unaddressed += 1
            continue
        media: dict[str, Any] = {"referer": MEDIA_REFERER, "durationMs": duration_ms}
        encryption = variant.get("encrypt_info") if isinstance(variant.get("encrypt_info"), dict) else {}
        spade = _map_string(encryption, "spade_a")
        if (spade or encryption.get("encrypt") is True
                or _map_string(encryption, "encryption_method") == "cenc-aes-ctr"):
            try:
                media["cencKey"] = content_key(spade)
            except HongguoAppError as exc:
                key_error = exc
                continue
        quality = _variant_quality(meta)
        media["quality"] = quality
        score = quality * 10 + (1 if codec in ("h264", "avc1") else 0)
        for address in addresses:
            choices.append({"media": {**media, "url": address}, "score": score})

    if choices:
        choices.sort(key=lambda item: -item["score"])
        best = dict(choices[0]["media"])
        best["variants"] = [choice["media"] for choice in choices]
        return best
    if key_error is not None:
        raise HongguoAppError(f"红果 App 媒体密钥不可用: {key_error.message}", "hongguo_app_key")
    detail = "已跳过不支持的编码" if unsupported and not unaddressed else (
        "返回的线路都没有播放地址" if unaddressed else "没有返回任何线路")
    raise HongguoAppError(f"红果 App 未返回兼容的媒体：{detail}", "hongguo_app_no_media")


def _fallback_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    entries = data.get("video_list")
    if isinstance(entries, list):
        return [entry for entry in entries if isinstance(entry, dict)]
    if isinstance(entries, dict):
        return [entry for entry in entries.values() if isinstance(entry, dict)]
    return []


def _fallback_variants(data: dict[str, Any]) -> list[dict[str, Any]]:
    seed = _map_string(data, "key_seed")
    variants: list[dict[str, Any]] = []
    version_error: Exception | None = None
    decoded = 0
    for entry in _fallback_entries(data):
        variant: dict[str, Any] = {
            "gear_des_key": _map_string(entry, "gear_des_key"),
            "video_meta": {
                "codec_type": _map_string(entry, "codec_type"),
                "definition": _map_string(entry, "definition"),
                "vwidth": _map_string(entry, "vwidth"),
                "vheight": _map_string(entry, "vheight"),
            },
        }
        for key in ("main_url", "backup_url_1", "backup_url_2"):
            try:
                address = _decode_play_url(_map_string(entry, key), seed)
            except HongguoAppError as exc:
                if exc.code != "hongguo_app_playurl":
                    raise
                version_error = exc
                continue
            if address:
                variant[key] = address
                decoded += 1
        spade = _map_string(entry, "spade_a")
        method = _map_string(entry, "encryption_method")
        if spade or method or entry.get("encrypt") is True:
            variant["encrypt_info"] = {"spade_a": spade, "encryption_method": method,
                                       "encrypt": entry.get("encrypt") is True}
        variants.append(variant)
    if version_error is not None and decoded == 0:
        raise version_error
    return variants


def _fetch_fallback_play(session: "HongguoAppSession", endpoint: str, codec: str) -> dict[str, Any]:
    if re.search(r"([?&])codec_type=[^&]*", endpoint):
        address = re.sub(r"([?&])codec_type=[^&]*", lambda m: f"{m.group(1)}codec_type={codec}", endpoint)
    else:
        address = endpoint + ("&" if "?" in endpoint else "?") + "codec_type=" + codec
    try:
        response = session.session.get(
            address,
            headers={"User-Agent": PLAYER_USER_AGENT, "Accept": "application/json"},
            timeout=20, allow_redirects=True,
        )
    except requests.RequestException as exc:
        raise HongguoAppError(f"红果备用线路请求失败：{exc}", "hongguo_app_fallback") from exc
    if response.status_code != 200:
        raise HongguoAppError(f"红果备用线路 HTTP {response.status_code}", "hongguo_app_fallback")
    try:
        result = response.json()
    except ValueError as exc:
        raise HongguoAppError("红果备用线路未返回有效数据", "hongguo_app_fallback") from exc
    data = result.get("video_info", {}).get("data") if isinstance(result, dict) else None
    if not isinstance(data, dict) or not data:
        raise HongguoAppError("红果备用线路未返回有效数据", "hongguo_app_fallback")
    return data


def _fallback_media(session: "HongguoAppSession", model: dict[str, Any],
                    original: Exception) -> dict[str, Any]:
    fallback = model.get("fallback_api") if isinstance(model.get("fallback_api"), dict) else {}
    endpoint = _map_string(fallback, "fallback_api")
    if not endpoint:
        raise original
    last_error: Exception | None = None
    for codec in ("1", "3"):
        try:
            data = _fetch_fallback_play(session, endpoint, codec)
            variants = _fallback_variants(data)
            return _select_app_media({"video_list": variants,
                                      "video_duration": _map_string(data, "video_duration")})
        except HongguoAppError as exc:
            if exc.code != "hongguo_app_no_media":
                raise HongguoAppError(
                    f"{getattr(original, 'message', original)}；备用线路：{exc.message}",
                    "hongguo_app_no_media") from exc
            last_error = exc
    raise HongguoAppError(
        f"{getattr(original, 'message', original)}；备用线路：{getattr(last_error, 'message', last_error)}",
        "hongguo_app_no_media")


def _media_from_model(session: "HongguoAppSession", model: dict[str, Any]) -> dict[str, Any]:
    try:
        return _select_app_media(model)
    except HongguoAppError as exc:
        if exc.code != "hongguo_app_no_media":
            raise
        return _fallback_media(session, model, exc)


def _tab_media(session: "HongguoAppSession", video_id: str) -> dict[str, Any]:
    query = {
        "video_id": video_id, "video_id_type": "0", "device_level": "1",
        "need_all_video_definition": "1", "need_mp4_align": "0", "use_os_player": "0",
        "video_platform": "1024", "source": "0", "from_video_id": "",
    }
    result = session.request("GET", VIDEO_TAB_PATH, query, None, v5=True)
    root = result.get("data") if isinstance(result.get("data"), dict) else {}
    holder = root.get("video_model_data") if isinstance(root.get("video_model_data"), dict) else {}
    entry = holder.get(video_id)
    if not isinstance(entry, dict) or not entry:
        raise HongguoAppError("红果 App 未返回所请求的分集播放信息", "hongguo_app_media")
    return _media_from_model(session, _video_model(entry))


def _player_media(session: "HongguoAppSession", video_id: str) -> dict[str, Any]:
    payload = {
        "biz_param": {
            "detail_page_version": 0, "device_level": 1, "disable_digg_stat": False,
            "disable_video_relate_book": False, "need_all_video_definition": True,
            "need_mp4_align": False, "use_os_player": False, "use_server_dns": False,
            "video_platform": 1024,
        },
        "mixed_video_id_map": {"1004": [video_id]}, "dr_scene": "player",
    }
    result = session.request("POST", VIDEO_MODEL_PATH, None, payload, playback=True)
    entries = result.get("data") if isinstance(result.get("data"), dict) else {}
    holder = entries.get("1004") if isinstance(entries.get("1004"), dict) else entries
    entry = holder.get(video_id)
    if not isinstance(entry, dict) or not entry:
        raise HongguoAppError("红果 App 未返回所请求的分集播放信息", "hongguo_app_media")
    return _media_from_model(session, _video_model(entry))


def _video_model(entry: dict[str, Any]) -> dict[str, Any]:
    raw = entry.get("video_model")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        text = _decode_text(raw) or raw
        try:
            model = json.loads(text)
        except ValueError as exc:
            raise HongguoAppError("红果 App 播放信息格式异常", "hongguo_app_media") from exc
        if not isinstance(model, dict):
            raise HongguoAppError("红果 App 播放信息格式异常", "hongguo_app_media")
        return model
    entries = entry.get("video_list")
    if isinstance(entries, list) and entries:
        return {"video_list": entries, "video_duration": entry.get("video_duration"),
                "duration": entry.get("duration")}
    return {}


def app_media(session: "HongguoAppSession", video_id: str) -> dict[str, Any]:
    """Resolve a playable media address for one episode video id."""
    if not str(video_id).isdigit():
        raise HongguoAppError("红果视频 ID 无效", "hongguo_app_media")
    try:
        return _tab_media(session, str(video_id))
    except HongguoAppError as tab_error:
        if tab_error.code == "hongguo_app_no_media":
            raise
    try:
        return _player_media(session, str(video_id))
    except HongguoAppError as player_error:
        if player_error.code == "hongguo_app_no_media":
            raise
        raise HongguoAppError(f"{tab_error.message}；播放器接口：{player_error.message}",
                              "hongguo_app_media") from player_error
