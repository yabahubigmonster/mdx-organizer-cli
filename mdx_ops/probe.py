"""视频规格探测：ffprobe 串行只读探测 + 本地限额 Range 转发 + spec_cache.json 缓存。

约定（2026-12-20 定稿，2026-12-21 实现）：
- 只根据视频自身参数判定；外挂字幕文件不参与。
- 命名只输出分辨率档（8K/4K/1080P/720P）与中文字幕 -C；其余规格完整存入缓存，不进命名。
- 分辨率不使用文件名猜测；不做未知档，按标准档位像素几何中点就近归档 8K/4K/1080P/720P，
  低于 720P 下限或长宽比异常等无法稳定分档的情况转 hold 交人工判断（不输出未知档后缀）。
- 中文字幕宽松一次探测：只有内封字幕流元数据明确指向中文才记 True；
  有字幕轨但语言未知/缺失、明确非中文、无字幕轨、探测失败均不输出 -C，不重试、不深究。
- 原文件名已有中文字幕标记时，沿用 True 并跳过字幕轨判定，只取分辨率。
- 串行探测；每个文件用本地 127.0.0.1 Range 代理转发（不把云盘直链交给 ffprobe），
  限额、限时、限请求数，失败直接记 unknown 并缓存，不重试、不回退完整下载。
"""
from __future__ import annotations

import http.server
import json
import os
import re
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .naming import VALID_EXTS, build_variant_key, folder_name_for, format_target_name
from .openlist import FatalAbort
from .planner import is_below_ad_video, is_below_threshold_video
from .privacy import scrub_secrets

CACHE_SCHEMA = 2
# 探测失败的 8 类 reason（与 failed_marker / planner 的失败前缀及中文标签一一对应）。
# resolution_probe_unknown 仅作兜底；缓存 schema 仍为 2，旧缓存缺 error_kind 时按 error 文本重分类。
PROBE_ERROR_REASONS: tuple[str, ...] = (
    "not_video_container",
    "no_video_stream",
    "probe_invalid_data",
    "probe_timeout",
    "probe_missing_raw_url",
    "probe_network_error",
    "probe_tool_error",
    "resolution_probe_unknown",
)

# 仅收录「确定不是视频」的容器/归档/图片魔数；未命中一律交给 ffprobe，绝不做否定推断。
# 以下常见视频/流媒体头故意不收录：
# - EBML 1A 45 DF A3：MKV/WebM 容器；
# - RIFF....AVI ：AVI 容器（RIFF 同时被 WAV/WebP 使用，必须看 offset 8，不能只匹配 RIFF）；
# - FLV、MPEG-PS 00 00 01 BA、MPEG-TS 0x47（步长 188）、ISO BMFF offset 4 的 ftyp：均为视频封装；
# - MPEG 音频帧/ID3 等音频头：可能是纯音频或音视频混流，交 ffprobe 判流类型（纯音频归 no_video_stream）。
NON_VIDEO_MAGICS: dict[str, bytes] = {
    "rar5": bytes.fromhex("52 61 72 21 1A 07 01 00"),
    "rar4": bytes.fromhex("52 61 72 21 1A 07 00"),
    "zip": b"PK\x03\x04",
    "7z": bytes.fromhex("37 7A BC AF 27 1C"),
    "gzip": bytes.fromhex("1F 8B 08"),
    "bzip2": b"BZh",
    "xz": bytes.fromhex("FD 37 7A 58 5A 00"),
    "zstd": bytes.fromhex("28 B5 2F FD"),
    "lz4": bytes.fromhex("04 22 4D 18"),
    "jpeg": bytes.fromhex("FF D8 FF"),
    "png": bytes.fromhex("89 50 4E 47 0D 0A 1A 0A"),
    "gif": b"GIF87a",
    "bmp": b"BM",
    "pdf": b"%PDF-",
    "ole": bytes.fromhex("D0 CF 11 E0 A1 B1 1A E1"),
}
# 同一格式的其他合法起始魔数：(返回的统一魔数名, 字节签名)。
_EXTRA_NON_VIDEO_MAGICS: tuple[tuple[str, bytes], ...] = (
    ("zip", b"PK\x05\x06"),  # ZIP 空归档 EOCD
    ("zip", b"PK\x07\x08"),  # ZIP spanned / data descriptor 起始
    ("gif", b"GIF89a"),
)

DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_BYTE_BUDGET = 100 * 1024 * 1024
DEFAULT_MAX_RANGE_BYTES = 16 * 1024 * 1024
DEFAULT_FIRST_RANGE_CAP = 4 * 1024 * 1024
DEFAULT_MAX_REQUESTS = 16
_READ_CHUNK = 64 * 1024

# 分辨率分档（2026-12-21 用户拍板：不做未知档，按最接近的行业标准档归档，差距过大交人工）：
# 锚点采用行业标准像素：
#   720P  = 1280×720  (SMPTE 296M)
#   1080P = 1920×1080 (SMPTE 274M / ITU-R BT.709)
#   4K    = 3840×2160 (ITU-R BT.2020 / UHD-1；DCI 4096×2160 同档)
#   8K    = 7680×4320 (ITU-R BT.2020 / UHD-2)
# 分界取相邻两档像素数的几何中点（等对数距离，避免线性像素数偏好高档）：
#   720P/1080P 分界 = sqrt(921600*2073600)  = 1,382,400
#   1080P/4K   分界 = sqrt(2073600*8294400) = 4,147,200
#   4K/8K      分界 = sqrt(8294400*33177600)=16,588,800
# 720P 下限保护：低于 720P 标准像素的 70%（645,120，约低于 960×540）视为差距过大；
# 长宽比限制：长/短边 > 2.5（超过 21:9 较多，如 32:9）视为无法按常规视频档位划分。
_RESOLUTION_ANCHORS = (
    ("720P", 1280 * 720),
    ("1080P", 1920 * 1080),
    ("4K", 3840 * 2160),
    ("8K", 7680 * 4320),
)
RESOLUTION_FLOOR_PIXELS = int(round(1280 * 720 * 0.70))  # 645120
RESOLUTION_MAX_ASPECT = 2.5
_BOUNDARY_720_1080 = int(round((1280 * 720 * 1920 * 1080) ** 0.5))       # 1,382,400
_BOUNDARY_1080_4K = int(round((1920 * 1080 * 3840 * 2160) ** 0.5))       # 4,147,200
_BOUNDARY_4K_8K = int(round((3840 * 2160 * 7680 * 4320) ** 0.5))         # 16,588,800
_ZH_LANGS = {"zh", "chi", "zho", "cmn", "yue", "chs", "cht", "chinese"}
_ZH_TITLE_RE = re.compile(r"中文|中字|简中|繁中|简体|繁体|简|繁|CHS|CHT|Chinese|Mandarin|Cantonese", re.I)
_HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}


class ProbeError(RuntimeError):
    pass


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def detect_non_video_container(head: bytes) -> str | None:
    """仅根据文件头前 512 字节识别确定非视频容器；未命中或字节过短返回 None。"""
    if not isinstance(head, (bytes, bytearray, memoryview)):
        return None
    data = bytes(head[:512])
    for name, magic in NON_VIDEO_MAGICS.items():
        if len(data) >= len(magic) and data.startswith(magic):
            return name
    for name, magic in _EXTRA_NON_VIDEO_MAGICS:
        if len(data) >= len(magic) and data.startswith(magic):
            return name
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    # ustar 位于 POSIX.1-2001 tar 头偏移 257 处（5 字节），不足 262 字节不匹配。
    if len(data) >= 262 and data[257:262] == b"ustar":
        return "tar"
    return None


def classify_probe_error(error: str) -> str:
    """把 ffprobe / 本地代理 / 解析错误文本归入 8 类探测失败 reason（先命中先返回）。"""
    text = str(error or "")
    low = text.lower()

    def has(*tokens: str) -> bool:
        return any(tok.lower() in low for tok in tokens)

    # a-c：显式语义标记优先（not_video_container 可能由远程嗅探覆盖或前缀文本携带）。
    if "not_video_container" in low:
        return "not_video_container"
    if "no_video_stream" in low:
        return "no_video_stream"
    if "missing_raw_url" in low:
        return "probe_missing_raw_url"
    # d：超时（须在通用工具异常之前，ffprobe_timeout 归探测超时）。
    if has("ffprobe_timeout", "timeouterror", "timeout", "timed out"):
        return "probe_timeout"
    # e：网络 / 上游读取失败（含代理 HTTP 4xx/5xx 透传给 ffprobe 的 Server returned 文本）。
    if (has(
        "upstream_", "upstream_http", "http error", "httperror", "byte_budget_exhausted",
        "too_many_requests", "range_not_satisfiable", "upstream_error", "upstream_status",
        "upstream_too_many_redirects", "upstream_content_range_mismatch", "upstream_ignored_range",
        "connection", "urlerror", "socket", "remotedisconnected", "incompleteread",
        "brokenpipe", "connectionreset", "server returned 4", "server returned 5",
        "http 400", "http 401", "http 403", "http 404", "http 408", "http 416", "http 429",
        "http 500", "http 502", "http 503", "http 504",
    ) or re.search(r"server returned\s+[45](?:\d{2}|xx)", low)):
        return "probe_network_error"
    # f：数据无法解析（须在工具异常前，ffprobe_exit=1 携带 Invalid data found 时归此类）。
    if has(
        "invalid data found", "moov atom not found", "could not find codec parameters",
        "end of file", "error while decoding", "invalid nal", "invalid data",
    ):
        return "probe_invalid_data"
    # g：ffprobe 工具自身缺失、启动/输出或视频参数结构异常。
    if has(
        "ffprobe_not_found", "ffprobe_spawn_failed", "ffprobe_invalid_json", "ffprobe_path_empty",
        "invalid_video_dimensions", "ffprobe_json_not_object", "ffprobe_streams_invalid",
        "filenotfounderror",
    ):
        return "probe_tool_error"
    # h：无法归类的兜底。
    return "resolution_probe_unknown"


def classify_resolution_detail(width, height) -> tuple[str, str]:
    """按标准档位像素几何中点分档，返回 (档位, 无法分档原因)。

    档位仅 8K/4K/1080P/720P，不设未知档；无法分档时档位为空字符串、原因为
    invalid_dimensions / aspect_ratio_out_of_range / below_720p_floor，
    由计划行标 hold 交人工判断。
    """
    try:
        w, h = int(width), int(height)
    except Exception:
        return "", "invalid_dimensions"
    if w <= 0 or h <= 0:
        return "", "invalid_dimensions"
    short, long = sorted((w, h))
    if long / short > RESOLUTION_MAX_ASPECT:
        return "", "aspect_ratio_out_of_range"
    pixels = w * h
    if pixels < RESOLUTION_FLOOR_PIXELS:
        return "", "below_720p_floor"
    if pixels < _BOUNDARY_720_1080:
        return "720P", ""
    if pixels < _BOUNDARY_1080_4K:
        return "1080P", ""
    if pixels < _BOUNDARY_4K_8K:
        return "4K", ""
    return "8K", ""


def classify_resolution(width, height) -> str:
    """返回 8K/4K/1080P/720P；无法稳定分档时返回空字符串（应转人工复核）。"""
    return classify_resolution_detail(width, height)[0]


def canonical_resolution_height(width, height):
    """历史库比较用规范分辨率（短边像素）；无效宽高返回 None。"""
    try:
        w, h = int(width), int(height)
    except Exception:
        return None
    if w <= 0 or h <= 0:
        return None
    return min(w, h)


def _parse_rate(value):
    text = str(value or "").strip()
    if not text or text in ("0/0", "N/A"):
        return None
    try:
        if "/" in text:
            num, den = text.split("/", 1)
            den_f = float(den)
            if den_f == 0:
                return None
            val = float(num) / den_f
        else:
            val = float(text)
        if val <= 0:
            return None
        return round(val, 3)
    except Exception:
        return None


def _is_chinese_subtitle_stream(stream: dict):
    tags = stream.get("tags") or {}
    lang = str(tags.get("language") or "").strip().lower().replace("_", "-")
    if lang and (lang in _ZH_LANGS or lang.startswith("zh-")):
        return True, f"language={lang}"
    title = str(tags.get("title") or "").strip()
    if title and _ZH_TITLE_RE.search(title):
        return True, f"title={title[:60]}"
    return False, None


def _pick_video_stream(streams: list[dict]):
    videos = [s for s in streams if s.get("codec_type") == "video"]
    for s in videos:
        disp = s.get("disposition") or {}
        if not disp.get("attached_pic"):
            return s
    return videos[0] if videos else None


def _hdr_info(video: dict):
    signals: list[str] = []
    transfer = str(video.get("color_transfer") or "").strip()
    primaries = str(video.get("color_primaries") or "").strip()
    colorspace = str(video.get("color_space") or "").strip()
    if transfer.lower() in _HDR_TRANSFERS:
        signals.append(f"color_transfer={transfer}")
    side_types: list[str] = []
    for item in video.get("side_data_list") or []:
        if isinstance(item, dict):
            name = str(item.get("side_data_type") or item.get("type") or "")
            if name:
                side_types.append(name)
                low = name.lower()
                if any(k in low for k in ("mastering", "content light", "dovi", "dolby vision")):
                    signals.append(f"side_data={name}")
    is_hdr = bool(signals)
    return {
        "is_hdr": is_hdr,
        "signals": signals,
        "color_transfer": transfer,
        "color_primaries": primaries,
        "color_space": colorspace,
        "side_data_types": side_types,
    }


def build_spec_summary(data: dict, video: dict | None = None) -> dict:
    """把 ffprobe 完整结果压缩成常用字段摘要（完整原始结果仍随缓存保存）。"""
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    video = video if video is not None else (_pick_video_stream(streams) or {})
    audios = []
    subtitles = []
    for s in streams:
        typ = s.get("codec_type")
        tags = s.get("tags") or {}
        if typ == "audio":
            audios.append({
                "index": s.get("index"),
                "codec_name": s.get("codec_name"),
                "profile": s.get("profile"),
                "channels": s.get("channels"),
                "channel_layout": s.get("channel_layout"),
                "sample_rate": s.get("sample_rate"),
                "bit_rate": s.get("bit_rate"),
                "language": tags.get("language"),
                "title": tags.get("title"),
            })
        elif typ == "subtitle":
            subtitles.append({
                "index": s.get("index"),
                "codec_name": s.get("codec_name"),
                "language": tags.get("language"),
                "title": tags.get("title"),
            })
    r_rate = video.get("r_frame_rate")
    a_rate = video.get("avg_frame_rate")
    fps = _parse_rate(a_rate) or _parse_rate(r_rate)
    return {
        "container": {
            "format_name": fmt.get("format_name"),
            "format_long_name": fmt.get("format_long_name"),
            "duration": fmt.get("duration"),
            "bit_rate": fmt.get("bit_rate"),
            "size": fmt.get("size"),
            "nb_streams": fmt.get("nb_streams"),
        },
        "fps": fps,
        "fps_text": {"r_frame_rate": r_rate, "avg_frame_rate": a_rate},
        "hdr": _hdr_info(video),
        "video": {
            "codec_name": video.get("codec_name"),
            "codec_long_name": video.get("codec_long_name"),
            "profile": video.get("profile"),
            "level": video.get("level"),
            "pix_fmt": video.get("pix_fmt"),
            "width": video.get("width"),
            "height": video.get("height"),
            "bit_rate": video.get("bit_rate"),
            "duration": video.get("duration"),
            "r_frame_rate": r_rate,
            "avg_frame_rate": a_rate,
            "color_transfer": video.get("color_transfer"),
            "color_primaries": video.get("color_primaries"),
            "color_space": video.get("color_space"),
            "color_range": video.get("color_range"),
        },
        "audio": audios,
        "subtitles": subtitles,
    }


def parse_ffprobe_json(data: dict) -> dict:
    """解析 ffprobe JSON，返回分辨率、中文字幕轨与摘要；不修改输入。"""
    if not isinstance(data, dict):
        raise ProbeError("ffprobe_json_not_object")
    streams = data.get("streams") or []
    if not isinstance(streams, list):
        raise ProbeError("ffprobe_streams_invalid")
    video = _pick_video_stream(streams)
    if not video:
        raise ProbeError("no_video_stream")
    width, height = video.get("width"), video.get("height")
    try:
        width, height = int(width), int(height)
    except Exception:
        raise ProbeError("invalid_video_dimensions")
    if width <= 0 or height <= 0:
        raise ProbeError("invalid_video_dimensions")
    label, res_reason = classify_resolution_detail(width, height)
    res_height = canonical_resolution_height(width, height)

    chinese = False
    evidence: list[str] = []
    for s in streams:
        if s.get("codec_type") != "subtitle":
            continue
        hit, why = _is_chinese_subtitle_stream(s)
        if hit:
            chinese = True
            if why and why not in evidence:
                evidence.append(why)
    return {
        "width": width,
        "height": height,
        "resolution": label,
        "resolution_manual": not bool(label),
        "resolution_reason": res_reason,
        "resolution_height": res_height,
        "subtitle_chinese": chinese,
        "subtitle_evidence": evidence,
        "summary": build_spec_summary(data, video),
    }


def make_unknown_entry(error: str, *, transfer: dict | None = None,
                       error_kind: str | None = None) -> dict:
    kind = classify_probe_error(error) if error_kind is None else str(error_kind)
    return {
        "schema": CACHE_SCHEMA,
        "status": "unknown",
        "error": str(error or "unknown_error")[:300],
        "error_kind": kind,
        "probed_at": now_iso(),
        "width": None,
        "height": None,
        "resolution": "",
        "resolution_manual": False,
        "resolution_reason": "",
        "resolution_height": None,
        "subtitle_chinese": False,
        "subtitle_evidence": [],
        "summary": {},
        "probe": None,
        "transfer": transfer or {},
    }


# ---------------------------------------------------------------------------
# 本地限额 Range 转发代理
# ---------------------------------------------------------------------------

@dataclass
class ProbeLimits:
    total_timeout: float = DEFAULT_TIMEOUT_SECONDS
    byte_budget: int = DEFAULT_BYTE_BUDGET
    max_range_bytes: int = DEFAULT_MAX_RANGE_BYTES
    first_range_cap: int = DEFAULT_FIRST_RANGE_CAP
    max_requests: int = DEFAULT_MAX_REQUESTS


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _same_origin(url_a: str, url_b: str) -> bool:
    if not url_a or not url_b:
        return False
    a, b = urllib.parse.urlsplit(url_a), urllib.parse.urlsplit(url_b)
    if a.scheme.lower() != b.scheme.lower() or (a.hostname or "").lower() != (b.hostname or "").lower():
        return False
    pa = a.port or (443 if a.scheme.lower() == "https" else 80)
    pb = b.port or (443 if b.scheme.lower() == "https" else 80)
    return pa == pb


def _open_upstream(raw_url: str, range_header: str, timeout: float, *, auth_origin: str = "", token: str = ""):
    """打开上游 Range 请求；跨域重定向时绝不携带 OpenList 令牌。"""
    opener = urllib.request.build_opener(_NoRedirectHandler())
    current = raw_url
    for _ in range(6):
        headers = {
            "Range": range_header,
            "Accept-Encoding": "identity",
            "User-Agent": "mdx-probe/1.2",
        }
        if token and _same_origin(current, auth_origin):
            headers["Authorization"] = token
        req = urllib.request.Request(current, headers=headers, method="GET")
        try:
            return opener.open(req, timeout=max(0.5, float(timeout)))
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                loc = exc.headers.get("Location") if exc.headers else None
                if loc:
                    current = urllib.parse.urljoin(current, loc)
                    continue
            raise
    raise ProbeError("upstream_too_many_redirects")


class LocalRangeProxy:
    """仅监听 127.0.0.1 的单文件 Range 转发代理。

    - ffprobe 只能访问带随机 token 的本地 URL，拿不到云盘直链；
    - 每个 Range 请求都会被限制长度（首段更小），并受总字节预算/总超时/请求数限制；
    - 上游请求复用 OpenListClient.limiter，保持 0.7s/请求节奏。
    """

    def __init__(self, raw_url: str, *, size: int, auth_origin: str = "", token: str = "",
                 limiter=None, limits: ProbeLimits | None = None, clock=time.monotonic):
        self.raw_url = raw_url
        self.size = int(size or 0)
        if self.size <= 0:
            raise ProbeError("invalid_file_size")
        self.auth_origin = auth_origin or ""
        self.token = token or ""
        self.limiter = limiter
        self.limits = limits or ProbeLimits()
        self.clock = clock
        self.started = clock()
        self.deadline = self.started + max(0.5, float(self.limits.total_timeout))
        self.local_token = secrets.token_urlsafe(18)
        self.lock = threading.Lock()
        self.requests = 0
        self.upstream_requests = 0
        # 预算预占记账：每个 206 请求在发响应头前按 Content-Length 一次性计入 bytes_used（提前断开不回退），
        # 因此 budget_exhausted 只会在后续请求发现剩余预算 ≤ 0 时置位，而不是在流式发送中途置位。
        self.bytes_used = 0
        self.budget_exhausted = False
        self.errors: list[str] = []
        self.server: http.server.ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    @property
    def file_url(self) -> str:
        if self.server is None:
            raise ProbeError("proxy_not_started")
        host, port = self.server.server_address[:2]
        if isinstance(host, bytes):
            host = host.decode("ascii", "ignore")
        return f"http://{host}:{port}/{self.local_token}"

    def stats(self) -> dict:
        return {
            "requests": self.requests,
            "upstream_requests": self.upstream_requests,
            "bytes_used": self.bytes_used,
            "byte_budget": self.limits.byte_budget,
            "max_range_bytes": self.limits.max_range_bytes,
            "first_range_cap": self.limits.first_range_cap,
            "budget_exhausted": self.budget_exhausted,
            "elapsed_seconds": round(max(0.0, self.clock() - self.started), 3),
            "errors": list(self.errors),
        }

    def start(self):
        proxy = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def do_HEAD(self):
                proxy._handle_head(self)

            def do_GET(self):
                proxy._handle_get(self)

        class _Server(http.server.ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.server = _Server(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        return self

    def stop(self):
        if self.server is not None:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
        if self.thread is not None:
            self.thread.join(timeout=2.0)
        self.server = None
        self.thread = None

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False

    def _authorized(self, handler) -> bool:
        path = urllib.parse.urlsplit(handler.path).path.lstrip("/")
        return bool(path) and secrets.compare_digest(path, self.local_token)

    def _send_json_error(self, handler, code: int, text: str):
        body = json.dumps({"error": text}).encode("utf-8")
        handler.send_response(code)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        if handler.command != "HEAD":
            try:
                handler.wfile.write(body)
            except Exception:
                pass
        handler.close_connection = True

    def _handle_head(self, handler):
        if not self._authorized(handler):
            self._send_json_error(handler, 403, "forbidden")
            return
        handler.send_response(200)
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Content-Length", str(self.size))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.close_connection = True

    def _parse_range(self, header_value: str):
        text = str(header_value or "").strip()
        if not text:
            return 0, None, False
        if not text.lower().startswith("bytes="):
            raise ProbeError("unsupported_range_unit")
        spec = text[6:].split(",", 1)[0].strip()
        if "-" not in spec:
            raise ProbeError("invalid_range")
        start_s, end_s = spec.split("-", 1)
        try:
            if start_s == "":
                suffix = int(end_s)
                if suffix <= 0:
                    raise ValueError
                return None, suffix, True
            start = int(start_s)
            end = int(end_s) if end_s != "" else None
            if start < 0 or (end is not None and end < start):
                raise ValueError
            return start, end, False
        except Exception:
            raise ProbeError("invalid_range")

    def _handle_get(self, handler):
        if not self._authorized(handler):
            self._send_json_error(handler, 403, "forbidden")
            return
        now = self.clock()
        if now >= self.deadline:
            self._send_json_error(handler, 504, "probe_timeout")
            return
        # 请求计数、预算检查、Range 解析与字节预占必须在同一临界区内原子完成：
        # 若等流式发送时再累加 bytes_used，并发请求会在前一个请求记账前重复使用同一份剩余预算，
        # 导致 Content-Length 算大、响应头发出后中途断流（客户端 IncompleteRead）。
        error_status = 0
        error_text = ""
        start = 0
        end = 0
        length = 0
        with self.lock:
            self.requests += 1
            req_no = self.requests
            if req_no > self.limits.max_requests:
                error_status, error_text = 503, "too_many_requests"
            else:
                remaining_budget = self.limits.byte_budget - self.bytes_used
                if remaining_budget <= 0:
                    self.budget_exhausted = True
                    error_status, error_text = 503, "byte_budget_exhausted"
                else:
                    try:
                        start, end_or_suffix, is_suffix = self._parse_range(handler.headers.get("Range"))
                        if is_suffix:
                            suffix = min(int(end_or_suffix), self.limits.max_range_bytes, self.size, remaining_budget)
                            if suffix <= 0:
                                raise ProbeError("empty_range")
                            start = self.size - suffix
                            end = self.size - 1
                        else:
                            start = 0 if start is None else int(start)
                            if start >= self.size:
                                error_status, error_text = 416, "range_not_satisfiable"
                            else:
                                cap = self.limits.first_range_cap if start == 0 else self.limits.max_range_bytes
                                wanted_end = self.size - 1 if end_or_suffix is None else min(int(end_or_suffix), self.size - 1)
                                length = min(wanted_end - start + 1, cap, remaining_budget)
                                if length <= 0:
                                    raise ProbeError("empty_range")
                                end = start + length - 1
                    except ProbeError as exc:
                        error_status, error_text = 416, str(exc)
                    if not error_status:
                        length = end - start + 1
                        # 发响应头前一次性预占，保证该响应可写满 Content-Length 字节。
                        self.bytes_used += length
        if error_status:
            self._send_json_error(handler, error_status, error_text)
            return

        range_header = f"bytes={start}-{end}"
        timeout_left = max(0.2, self.deadline - self.clock())
        status = None
        resp = None
        try:
            if self.limiter is not None:
                self.limiter.wait()
            with self.lock:
                self.upstream_requests += 1
            resp = _open_upstream(
                self.raw_url, range_header, timeout_left,
                auth_origin=self.auth_origin, token=self.token,
            )
            status = resp.getcode()
            if status == 206:
                cr = str(resp.headers.get("Content-Range") or "")
                m = re.match(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", cr)
                if m and int(m.group(1)) != start:
                    raise ProbeError("upstream_content_range_mismatch")
            elif status == 200:
                if start != 0:
                    raise ProbeError("upstream_ignored_range")
            else:
                raise ProbeError(f"upstream_status_{status}")
        except urllib.error.HTTPError as exc:
            try:
                exc.close()
            except Exception:
                pass
            self._send_json_error(handler, exc.code if 400 <= int(exc.code) < 600 else 502, f"upstream_http_{exc.code}")
            return
        except Exception as exc:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
            self._send_json_error(handler, 502, f"upstream_error:{type(exc).__name__}")
            return

        handler.send_response(206)
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Content-Range", f"bytes {start}-{end}/{self.size}")
        handler.send_header("Content-Length", str(length))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.close_connection = True

        written = 0
        try:
            # 预算已在发响应头前按 length 一次性预占：这里只需按 length 读满上游并写给客户端。
            while written < length:
                if self.clock() >= self.deadline:
                    raise ProbeError("probe_timeout_stream")
                chunk = resp.read(min(_READ_CHUNK, length - written))
                if not chunk:
                    raise ProbeError("upstream_eof_early")
                handler.wfile.write(chunk)
                written += len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            # ffprobe 关闭连接（例如拿到足够头部）属正常；已预占的预算不回退。
            pass
        except Exception as exc:
            with self.lock:
                msg = scrub_secrets(
                    f"{type(exc).__name__}:{str(exc)[:120]}",
                    secrets=[self.token, self.local_token],
                )
                msg = msg.replace(self.raw_url, "<upstream>")
                if msg not in self.errors:
                    self.errors.append(msg)
            # 已发送响应头，只能断开连接让 ffprobe 感知不完整。
            handler.close_connection = True
        finally:
            try:
                resp.close()
            except Exception:
                pass


def build_ffprobe_cmd(ffprobe_path: str, url: str) -> list[str]:
    """构造 ffprobe 命令；扩大 probesize/analyzeduration 以覆盖 moov 后置或大头部文件。"""
    return [
        str(ffprobe_path), "-v", "error", "-hide_banner",
        "-probesize", "32M", "-analyzeduration", "10M",
        "-show_format", "-show_streams", "-of", "json", str(url),
    ]


def run_ffprobe_json(ffprobe_path: str, url: str, timeout: float) -> dict:
    """调用 ffprobe 读取本地代理 URL，返回解析后的 JSON；错误信息不含本地 token URL。"""
    path = str(ffprobe_path or "").strip()
    if not path:
        raise ProbeError("ffprobe_path_empty")
    if not (os.path.isfile(path) or _which(path)):
        raise ProbeError("ffprobe_not_found")
    cmd = build_ffprobe_cmd(path, url)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", creationflags=creationflags,
        )
    except Exception as exc:
        raise ProbeError(f"ffprobe_spawn_failed:{type(exc).__name__}") from exc
    try:
        out, err = proc.communicate(timeout=max(1.0, float(timeout)))
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.communicate(timeout=3)
        except Exception:
            pass
        raise ProbeError("ffprobe_timeout")
    err = str(err or "").replace(url, "<local-proxy>").replace("127.0.0.1", "<local-proxy>")
    err = scrub_secrets(err)
    if proc.returncode != 0:
        raise ProbeError(f"ffprobe_exit={proc.returncode}:{err.strip()[:200]}")
    try:
        return json.loads(out)
    except Exception as exc:
        raise ProbeError("ffprobe_invalid_json") from exc


def _which(name: str) -> str:
    import shutil
    return shutil.which(name) or ""


def _sniff_remote_non_video_magic(raw_url: str, *, timeout: float, auth_origin: str = "",
                                  token: str = "", limiter: Any = None) -> str | None:
    """仅在远程 ffprobe 失败后补读前 512 字节嗅探魔数；任何异常静默忽略。"""
    resp = None
    try:
        if limiter is not None:
            limiter.wait()
        resp = _open_upstream(
            raw_url, "bytes=0-511", timeout, auth_origin=auth_origin, token=token,
        )
        status = resp.getcode() if hasattr(resp, "getcode") else getattr(resp, "status", None)
        # 206 为正常 Range；200 表示服务端忽略 Range，只读前 512 字节后立即关闭，绝不整文件读取。
        # 模拟对象未提供数值状态码时不据此拒绝。
        if isinstance(status, int) and status not in (200, 206):
            return None
        head = resp.read(512)
        return detect_non_video_container(head)
    except Exception:
        return None
    finally:
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass


def probe_file(client, path: str, *, ffprobe_path: str, size: int | None = None,
               timeout: float = DEFAULT_TIMEOUT_SECONDS, limits: ProbeLimits | None = None) -> dict:
    """探测单个文件（只读）。失败/超时一律返回 unknown 条目，不重试。

    本地直连客户端先读前 512 字节做非视频魔数识别（命中不调 ffprobe），未命中再用本机文件路径
    调 ffprobe；远程模式正常成功路径不做预嗅探，仅在 ffprobe/代理失败后补读前 512 字节。
    """
    if getattr(client, "is_local", False):
        local_target = ""
        try:
            local_target = client.local_fs_path(path)
            head = b""
            try:
                with open(local_target, "rb") as fh:
                    head = fh.read(512)
            except Exception:
                head = b""
            magic = detect_non_video_container(head) if head else None
            if magic is not None:
                return make_unknown_entry(
                    f"not_video_container:{magic}", error_kind="not_video_container",
                )
            data = run_ffprobe_json(ffprobe_path, local_target, float(timeout))
            parsed = parse_ffprobe_json(data)
            return {
                "schema": CACHE_SCHEMA,
                "status": "ok",
                "error": None,
                "probed_at": now_iso(),
                **parsed,
                "probe": data,
                "transfer": {},
            }
        except Exception as exc:
            msg = scrub_secrets(f"{type(exc).__name__}: {exc}", secrets=[local_target])
            if local_target:
                msg = msg.replace(local_target, "<local-file>")
            error_kind = classify_probe_error(msg)
            return make_unknown_entry(msg, error_kind=error_kind)
    started = time.monotonic()
    transfer: dict = {}
    local_url = ""
    raw_url = ""
    lim = limits or ProbeLimits(total_timeout=timeout)
    try:
        info = client.get_file_info(path)
        raw_url = str(info.get("raw_url") or info.get("url") or "")
        if not raw_url:
            raise ProbeError("missing_raw_url")
        real_size = int(info.get("size") or size or 0)
        with LocalRangeProxy(
            raw_url, size=real_size, auth_origin=getattr(client, "base", ""),
            token=getattr(client, "token", ""), limiter=getattr(client, "limiter", None), limits=lim,
        ) as proxy:
            local_url = proxy.file_url
            remaining = max(1.0, float(lim.total_timeout) - (time.monotonic() - started))
            data = run_ffprobe_json(ffprobe_path, local_url, remaining)
            transfer = proxy.stats()
        parsed = parse_ffprobe_json(data)
        return {
            "schema": CACHE_SCHEMA,
            "status": "ok",
            "error": None,
            "probed_at": now_iso(),
            **parsed,
            "probe": data,
            "transfer": transfer,
        }
    except FatalAbort:
        # OpenList 全局异常（鉴权/限流重试耗尽等）应中止计划，不能把单文件缓存成 unknown。
        raise
    except Exception as exc:
        msg = f"{type(exc).__name__}: {exc}"
        if local_url:
            msg = msg.replace(local_url, "<local-proxy>")
        token = getattr(client, "token", "") or ""
        if token:
            msg = msg.replace(token, "<token>")
        msg = re.sub(r"http://127\.0\.0\.1:\d+/\S+", "<local-proxy>", msg)
        msg = scrub_secrets(msg, secrets=[token])
        if not transfer and "proxy" in locals():
            try:
                transfer = proxy.stats()
            except Exception:
                transfer = {}
        error_kind = classify_probe_error(msg)
        # 嗅探失败或未命中不改变原 ffprobe 错误文本与原分类；命中才覆盖为 not_video_container。
        if raw_url:
            sniff_timeout = min(10.0, max(0.1, float(lim.total_timeout) - (time.monotonic() - started)))
            magic = _sniff_remote_non_video_magic(
                raw_url, timeout=sniff_timeout, auth_origin=str(getattr(client, "base", "") or ""),
                token=str(token), limiter=getattr(client, "limiter", None),
            )
            if magic is not None:
                error_kind = "not_video_container"
        return make_unknown_entry(msg, transfer=transfer, error_kind=error_kind)


# ---------------------------------------------------------------------------
# 缓存
# ---------------------------------------------------------------------------

def spec_cache_key(path: str, size, modified) -> str:
    return f"{path}|{int(size or 0)}|{'' if modified is None else modified}"


class SpecCache:
    """按 路径+大小+修改时间 缓存探测结果；unknown 同样缓存，避免重复探测。"""

    def __init__(self, path: str, *, save_every: int = 5):
        self.path = str(Path(path).expanduser().resolve())
        self.save_every = max(1, int(save_every or 1))
        self.entries: dict[str, dict] = {}
        self.dirty = 0
        self.load_warning = None
        p = Path(self.path)
        if p.exists():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw.get("schema") == CACHE_SCHEMA and isinstance(raw.get("entries"), dict):
                    self.entries = raw["entries"]
                else:
                    self.load_warning = "cache_schema_mismatch"
            except Exception as exc:
                self.load_warning = f"cache_read_error:{type(exc).__name__}"

    def get(self, path: str, size, modified) -> dict | None:
        entry = self.entries.get(spec_cache_key(path, size, modified))
        if isinstance(entry, dict):
            return entry
        return None

    def set(self, path: str, size, modified, entry: dict):
        self.entries[spec_cache_key(path, size, modified)] = entry
        self.dirty += 1
        if self.dirty >= self.save_every:
            self.save()

    def save(self):
        p = Path(self.path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        payload = {"schema": CACHE_SCHEMA, "updated_at": now_iso(), "entries": self.entries}
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
        self.dirty = 0

    def close(self):
        if self.dirty:
            self.save()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


# ---------------------------------------------------------------------------
# 接入计划行
# ---------------------------------------------------------------------------

def apply_probe_entry(row: dict, entry: dict, dest_root: str = "") -> dict:
    """把探测结果写回计划行：分辨率 / 内封中文字幕 / 目标名 / variant_key。"""
    if "subtitle_from_name" not in row:
        row["subtitle_from_name"] = bool(row.get("subtitle"))
    ok = isinstance(entry, dict) and entry.get("status") == "ok"
    label = str(entry.get("resolution") or "") if ok else ""
    manual = bool(ok and not label)
    entry_kind = entry.get("error_kind") if isinstance(entry, dict) else None
    fail_reason = ""
    if not ok:
        if entry_kind in PROBE_ERROR_REASONS:
            fail_reason = str(entry_kind)
        else:
            fail_reason = classify_probe_error(str((entry or {}).get("error") or ""))
    row["probe_status"] = entry.get("status") if isinstance(entry, dict) else "unknown"
    row["probe_error"] = None if ok else (entry or {}).get("error")
    row["probe_error_kind"] = None if ok else fail_reason
    row["width"] = entry.get("width") if ok else None
    row["height"] = entry.get("height") if ok else None
    row["resolution"] = label
    row["resolution_manual"] = manual
    row["resolution_reason"] = (entry.get("resolution_reason") or "") if ok else ""
    row["resolution_height"] = entry.get("resolution_height") if ok else None
    row["spec_summary"] = entry.get("summary") if ok else None

    if row.get("subtitle_from_name"):
        subtitle = True
        row["subtitle_source"] = "name"
    elif ok and entry.get("subtitle_chinese"):
        subtitle = True
        row["subtitle_source"] = "embedded"
    else:
        subtitle = False
        row["subtitle_source"] = None
    row["subtitle"] = subtitle
    row["subtitle_evidence"] = list(entry.get("subtitle_evidence") or []) if ok else []

    number = row.get("number")
    if not number:
        return row
    attrs = row.get("attributes") or {}
    target_name = format_target_name(
        number, row.get("ext") or "",
        ltx=bool(attrs.get("ltx")), cracked=bool(attrs.get("cracked")),
        leaked=bool(attrs.get("leaked")), uncensored=bool(attrs.get("uncensored")),
        subtitle=subtitle, part=row.get("part"), extra=row.get("extra"),
        resolution=label or None,
    )
    row["target_name"] = target_name
    row["variant_key"] = build_variant_key(
        number, row.get("extra"), row.get("mosaic") or "", subtitle, label or None,
    )
    # 文件名先确定字幕 -C（可能来自探测补充），目录名同步更新为 <号>[mosaic][-C]。
    folder = folder_name_for(number, mosaic=row.get("mosaic") or "", subtitle=subtitle)
    row["folder"] = folder
    if row.get("parent_rel"):
        row["folder_rel"] = f"{row['parent_rel']}/{folder}"
    else:
        row["folder_rel"] = folder
    if dest_root and row.get("folder_rel") and target_name:
        row["target_path"] = f"{dest_root}/{row['folder_rel']}/{target_name}"
    # 不做未知档：探测失败或分辨率无法稳定归入四档时，不自动归档，标 hold 交人工判断。
    # 若该行原本已因流出等原因 hold，则保留原 hold 原因，不覆盖。
    if row.get("action") != "hold":
        if not ok:
            row["action"] = "hold"
            row["reason"] = fail_reason
        elif manual:
            row["action"] = "hold"
            row["reason"] = "resolution_manual_review"
        else:
            row["action"] = None
            row["reason"] = None
    return row


def probe_rows(rows: list[dict], client, cfg, *, cache: SpecCache | None = None,
               probe_fn=None, progress_cb=None) -> dict:
    """串行探测所有带番号的视频候选行（hold/unparsed/低于固定广告阈值或可选阈值视频不探测），原地更新行。"""
    started = time.monotonic()
    dest_root = getattr(cfg, "dest_root", "") or getattr(cfg, "temp_root", "")
    ffprobe_path = getattr(cfg, "ffprobe_path", "") or ""
    timeout = float(getattr(cfg, "probe_timeout_seconds", DEFAULT_TIMEOUT_SECONDS) or DEFAULT_TIMEOUT_SECONDS)
    summary: dict[str, Any] = {
        "candidates": 0, "probed": 0, "cache_hits": 0, "ok": 0, "unknown": 0,
        "cache_unknown_hits": 0, "unknown_reasons": {},
        "resolution_counts": {}, "resolution_manual": 0,
        "subtitle_from_name": 0, "subtitle_embedded_added": 0, "subtitle_total": 0,
        "bytes_used": 0, "upstream_requests": 0, "duration_seconds": 0.0,
    }
    threshold_bytes = int(getattr(cfg, "threshold_bytes", 0) or 0)
    candidates = [
        r for r in rows
        if r.get("number") and (r.get("ext") in VALID_EXTS) and r.get("action") != "hold"
        and not r.get("below_ad_threshold") and not r.get("below_threshold")
        and not is_below_ad_video(r)
        and not is_below_threshold_video(r, threshold_bytes)
    ]
    summary["candidates"] = len(candidates)
    for idx, row in enumerate(candidates, 1):
        if "subtitle_from_name" not in row:
            row["subtitle_from_name"] = bool(row.get("subtitle"))
        entry = None
        cache_hit = False
        if cache is not None:
            entry = cache.get(row["path"], row["size"], row.get("modified"))
            if entry is not None:
                cache_hit = True
                summary["cache_hits"] += 1
        if entry is None:
            if probe_fn is not None:
                try:
                    entry = probe_fn(row)
                except Exception as exc:
                    entry = make_unknown_entry(scrub_secrets(f"{type(exc).__name__}: {exc}"))
            else:
                entry = probe_file(
                    client, row["path"], ffprobe_path=ffprobe_path,
                    size=row.get("size"), timeout=timeout,
                )
            summary["probed"] += 1
            if cache is not None:
                cache.set(row["path"], row["size"], row.get("modified"), entry)
        apply_probe_entry(row, entry, dest_root)
        if entry.get("status") == "ok":
            summary["ok"] += 1
            label = entry.get("resolution") or ""
            key = label or "manual"
            summary["resolution_counts"][key] = summary["resolution_counts"].get(key, 0) + 1
            if not label:
                summary["resolution_manual"] += 1
            if row.get("subtitle_from_name"):
                summary["subtitle_from_name"] += 1
            elif entry.get("subtitle_chinese"):
                summary["subtitle_embedded_added"] += 1
            transfer = entry.get("transfer") or {}
            summary["bytes_used"] += int(transfer.get("bytes_used") or 0)
            summary["upstream_requests"] += int(transfer.get("upstream_requests") or 0)
        else:
            summary["unknown"] += 1
            unknown_reason = str(row.get("reason") or "resolution_probe_unknown")
            unknown_reasons = summary["unknown_reasons"]
            unknown_reasons[unknown_reason] = unknown_reasons.get(unknown_reason, 0) + 1
            if cache_hit:
                summary["cache_unknown_hits"] += 1
        if row.get("subtitle"):
            summary["subtitle_total"] += 1
        if progress_cb is not None:
            try:
                progress_cb(idx, len(candidates), summary)
            except Exception:
                pass
    if cache is not None:
        cache.close()
    summary["duration_seconds"] = round(time.monotonic() - started, 2)
    return summary