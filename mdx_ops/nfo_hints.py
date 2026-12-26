"""NFO 国产线索接口（待开发项；当前版本不内置读取，默认关闭）。

设计依据（仅参考规则，独立重写；未复制上游代码）：
- MDCx `mdcx/core/nfo.py:417-431`：解析 NFO 的 `<tag>` 文本，出现“国产/國產”时把
  mosaic 判为“国产”，且优先级高于 破解/有码/流出/无码/里番/动漫；
- MDCx `mdcx/core/nfo.py:183-201` 与 `models/types.py:193-203`：国产的 country 为 CN，
  写 NFO 时输出 `<countrycode>CN</countrycode>`；
- MDCx `mdcx/core/file.py:643-672`：旧 NFO 读取只在本地文件已有路径判断结果为空时作为回退，
  不覆盖文件名/路径已确定的类型；同名 NFO 为 `<视频同 stem>.nfo`。

本工具的接入原则（未来若启用）：
1. 默认关闭（NFO_HINT_ENABLED_BY_DEFAULT=False），当前 `plan/apply/repair` 不读取也不下载 NFO；
2. 仅作为离线识别（文件名/目录链/番号前缀）未给出国产结论时的补充，不覆盖显式强规则；
3. 读取同名 `.nfo` 前先限制大小（默认 1 MiB），编码按 utf-8-sig / utf-8 / gb18030 尝试；
4. 判定结果保留 `domestic: True/False/None`、置信度与理由，冲突写 reasons，交调用方决定是否 hold。

判定规则（纯函数 `detect_domestic_from_nfo_text`）：
- `<tag>` / `<genre>` 中出现“国产”或“國產” → `domestic=True, confidence=high`（有其它类型 tag 时记 conflict）；
- 否则 `<countrycode>` 为 `CN` 且无其它明确类型 tag → `domestic=True, confidence=medium`；
- 否则存在明确非国产类型 tag（破解/无码/流出/有码/里番/动漫）→ `domestic=False, confidence=high`；
- 否则 `<countrycode>` 非空且非 `CN` → `domestic=False, confidence=medium`；
- 其余 → `domestic=None, confidence=none`（未知，不提供判断）。
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from html import unescape
from typing import Protocol, runtime_checkable

NFO_HINT_PROTOCOL_VERSION = 1
NFO_HINT_ENABLED_BY_DEFAULT = False
NFO_MAX_BYTES = 1024 * 1024
NFO_ENCODINGS = ("utf-8-sig", "utf-8", "gb18030")

_NFO_DOMESTIC_TAGS = ("国产", "國產")
_NFO_OTHER_MOSAIC_TAGS = (
    "无码破解", "無碼破解", "无码流出", "無碼流出", "破解", "流出",
    "无码", "無碼", "無修正", "有码", "有碼", "里番", "裏番", "动漫", "動漫",
)
_TAG_RE = re.compile(r"<(?:(?:[A-Za-z0-9_]+):)?(tag|genre)\b[^>]*>(.*?)</(?:(?:[A-Za-z0-9_]+):)?\1\s*>",
                     re.I | re.S)
_COUNTRY_RE = re.compile(r"<(?:(?:[A-Za-z0-9_]+):)?countrycode\b[^>]*>(.*?)</(?:(?:[A-Za-z0-9_]+):)?countrycode\s*>",
                         re.I | re.S)
_INNER_TAG_RE = re.compile(r"<[^>]+>")


class NfoHintTooLarge(ValueError):
    """NFO 超过大小上限时抛出；未来读取器应在读取前/后检查上限。"""


@dataclass(frozen=True)
class NfoHintResult:
    domestic: bool | None
    confidence: str = "none"
    reasons: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    country_code: str = ""
    parser: str = "none"


def decode_nfo_bytes(data: bytes | str, *, max_bytes: int = NFO_MAX_BYTES) -> str:
    """把 NFO 原始字节按受控编码解码；超过大小上限抛 NfoHintTooLarge。"""
    if isinstance(data, str):
        return data
    if len(data) > int(max_bytes):
        raise NfoHintTooLarge(f"NFO 超过大小上限：{len(data)} > {max_bytes} bytes")
    last = None
    for enc in NFO_ENCODINGS:
        try:
            return data.decode(enc)
        except UnicodeDecodeError as exc:
            last = exc
    raise UnicodeDecodeError("nfo", b"", 0, 1, f"无法按受控编码解码：{last}")


def _split_tag_text(text: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"[,，;；\n]+", str(text or "")) if p.strip()]
    return parts or ([str(text).strip()] if str(text or "").strip() else [])


def _parse_nfo_xml(text: str) -> tuple[list[str], str, str]:
    root = ET.fromstring(text)
    tags: list[str] = []
    country = ""
    for el in root.iter():
        local = str(el.tag or "").rsplit("}", 1)[-1].lower()
        if local in ("tag", "genre"):
            raw = "".join(el.itertext()).strip()
            tags.extend(_split_tag_text(raw))
        elif local == "countrycode":
            val = "".join(el.itertext()).strip().upper()
            if val:
                country = val
    return tags, country, "xml"


def _parse_nfo_regex(text: str) -> tuple[list[str], str, str]:
    tags: list[str] = []
    for m in _TAG_RE.finditer(text):
        raw = unescape(_INNER_TAG_RE.sub("", m.group(2) or "")).strip()
        tags.extend(_split_tag_text(raw))
    country = ""
    cm = _COUNTRY_RE.search(text)
    if cm:
        country = unescape(_INNER_TAG_RE.sub("", cm.group(1) or "")).strip().upper()
    return tags, country, "regex_fallback"


def detect_domestic_from_nfo_text(text_or_bytes: bytes | str, *,
                                   max_bytes: int = NFO_MAX_BYTES) -> NfoHintResult:
    """纯函数：从 NFO 内容判断国产线索，不读取文件/网络。

    当前版本未接入计划/执行流程；未来读取器只需先调用本函数并自行决定是否采用提示。
    """
    text = decode_nfo_bytes(text_or_bytes, max_bytes=max_bytes)
    try:
        tags, country, parser = _parse_nfo_xml(text)
    except Exception:
        tags, country, parser = _parse_nfo_regex(text)
    # 去重并保持稳定顺序
    tags = list(dict.fromkeys(t for t in tags if t))
    tag_tuple = tuple(tags)
    tag_join = ",".join(tags)

    domestic_hits = [w for w in _NFO_DOMESTIC_TAGS if w in tag_join]
    other_hits = [w for w in _NFO_OTHER_MOSAIC_TAGS if w in tag_join]
    reasons: list[str] = []
    if domestic_hits:
        reasons.append("tag:" + "/".join(domestic_hits))
        if other_hits:
            reasons.extend("conflict:" + w for w in other_hits)
        return NfoHintResult(True, "high", tuple(reasons), tag_tuple, country, parser)

    if country == "CN" and not other_hits:
        return NfoHintResult(True, "medium", ("countrycode:CN",), tag_tuple, country, parser)

    if other_hits:
        reasons.extend("tag:" + w for w in other_hits)
        if country:
            reasons.append("countrycode:" + country)
        return NfoHintResult(False, "high", tuple(reasons), tag_tuple, country, parser)

    if country and country != "CN":
        return NfoHintResult(False, "medium", ("countrycode:" + country,), tag_tuple, country, parser)

    return NfoHintResult(None, "none", (), tag_tuple, country, parser)


@runtime_checkable
class NfoHintProvider(Protocol):
    """未来 NFO 读取器接口：默认实现必须不联网、不读文件，返回 None。"""

    enabled: bool

    def get_hint(self, video_path: str, nfo_path: str) -> NfoHintResult | None:
        ...


class DisabledNfoHintProvider:
    """当前版本默认实现：不读取 NFO，恒返回 None。"""

    enabled = False

    def get_hint(self, video_path: str, nfo_path: str) -> NfoHintResult | None:
        return None


def build_nfo_hint_provider(enabled: bool = NFO_HINT_ENABLED_BY_DEFAULT) -> NfoHintProvider:
    """工厂接口：当前仅支持关闭；启用需等后续待开发项实现真实读取器。"""
    if enabled:
        raise NotImplementedError("NFO 国产识别读取器尚未实现（待开发项）；当前版本请保持关闭")
    return DisabledNfoHintProvider()