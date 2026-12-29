"""番号识别与命名规则（MDx 标准命名规范 v1）。

本模块定义本工具独立维护的命名与分类规则：
- `number` 只保留番号本体（Z 保留在番号内）；
- `C`/`CH` 识别为字幕后缀（`-C`）；
- `U`/`UC`（以及 `HACK`/`UMR`/破解）识别为无码破解属性；`UC` 同时带字幕；
- 版本属性优先级：LTX > 破解 > 流出 > 无码 > 有码；
- 无码属性在目标名中输出 `-无码`；
- `V/R/B/S/E` 无独立属性语义，作为噪声忽略；`Z` 保留在番号本体；
- 目录 `<number>[mosaic][-C]`；文件 `<number>[mosaic][-分辨率][-C][-cd<part>].<ext>`，
  mosaic 在分辨率之前、分辨率在 -C 之前（内置探测启用后输出 8K/4K/1080P/720P，非标准档不输出）；
- LTX 不再作为批次默认，只由文件夹版本规则（`folder_version_rules`）或文件名自身 `LTX` 标记触发；
- 版本属性检测顺序：文件名优先，文件名没有任何版本标注时回退到直接父目录名；字幕仍只由文件名/内嵌探测决定；
- 版本档位：LTX > 破解 > 流出 > 无码 > 有码；流出不再人工 hold；
- 国产识别：原始文件名 / source_root 以下目录链关键词 + 番号前缀规则（MD 4 位以上且排除 MDVR、MKY、91CM/91MS 等），
  仅决定顶层分类 `国产`，不改变版本属性、后缀与择优顺序；FC2 顶层仍优先于国产。
"""
from __future__ import annotations

import os
import re
import unicodedata
from typing import Any

from .config import normalize_folder_version
from .failed_marker import split_failed_marker
from .third_party.mdcx import is_uncensored_number

VALID_EXTS = {".mp4", ".mkv", ".wmv", ".avi", ".ts", ".m4v", ".mov", ".mpg", ".mpeg", ".flv", ".rmvb", ".webm", ".m2ts", ".vob"}
VIDEO_EXTS = VALID_EXTS | {".iso", ".mts", ".3gp", ".divx", ".f4v", ".mxf", ".ogm", ".ogv"}
SUBTITLE_EXTS = {".srt", ".ass", ".ssa", ".sub", ".vtt", ".idx", ".sup", ".smi", ".lrc"}

# 外挂字幕与视频同名或仅在视频 stem 后追加语言/版本标签（如 .zh / _chs / .zh-CN.forced）。
# 只认受控标签，避免把同目录另一部作品的 `ABC-123-C.srt` 误配给 `ABC-123.mp4`。
_SUBTITLE_TAG_WORDS = {
    "zh", "chi", "zho", "cmn", "yue", "chs", "cht", "chinese", "cn", "sc", "tc",
    "hans", "hant", "zhcn", "zhtw", "zhhans", "zhhant", "gb", "big5",
    "en", "eng", "english", "ja", "jpn", "jp", "japanese", "ko", "kor", "kr", "korean",
    "default", "forced", "sdh", "cc", "sd", "sub", "subs", "simplified", "traditional",
    "mandarin", "cantonese", "bilingual", "dual", "zh_en", "eng_chs", "chs_eng",
    "中文", "中字", "简体", "繁体", "简中", "繁中", "中英", "双语", "英中", "字幕",
}


def split_subtitle_ext(name: str):
    """拆出字幕后缀（只接受 SUBTITLE_EXTS），返回 (stem, ext.lower())；非字幕返回 (None, None)。"""
    stem, ext = os.path.splitext(str(name or ""))
    ext_l = ext.lower()
    if ext_l not in SUBTITLE_EXTS:
        return None, None
    return stem, ext_l


def subtitle_remainder_for_video(sub_name: str, video_name: str) -> str | None:
    """若字幕属于该视频，返回保留的字幕标签余段（如 ''、'.zh'、'_chs'）；否则 None。

    识别失败视频/字幕可能带固定失败前缀；比较时先剥离前缀，兼容“视频已标记但字幕
    尚未标记”的中断续跑场景，同时避免把前缀差异误当成字幕语言余段。
    """
    _, sub_base = split_failed_marker(sub_name)
    sub_stem, sub_ext = split_subtitle_ext(sub_base)
    if sub_stem is None:
        return None
    _, video_base = split_failed_marker(video_name)
    video_stem = os.path.splitext(str(video_base or ""))[0]
    if not video_stem:
        return None
    if sub_stem.casefold() == video_stem.casefold():
        return ""
    if not sub_stem.casefold().startswith(video_stem.casefold()):
        return None
    rest = sub_stem[len(video_stem):]
    if not rest or rest[0] not in "._- ":
        return None
    tokens = [t for t in re.split(r"[._\-\s]+", rest) if t]
    if not tokens:
        return None
    if all(t.casefold() in _SUBTITLE_TAG_WORDS for t in tokens):
        return rest
    return None


def subtitle_target_name(video_target_name: str, subtitle_name: str, remainder: str) -> str:
    """把字幕后缀同步为视频目标名，保留原字幕标签余段与扩展名。"""
    _, sub_ext = split_subtitle_ext(subtitle_name)
    video_stem = os.path.splitext(str(video_target_name or ""))[0]
    if not sub_ext or not video_stem:
        return subtitle_name
    return f"{video_stem}{remainder}{sub_ext}"

DOMAIN_AT = re.compile(r"(?i)(?<![A-Z0-9-])[A-Z0-9][A-Z0-9._-]{0,40}\.(?:com|la|net|org|cc|me|tv|vip)\s*@")
URL_AT = re.compile(r"(?i)\[url=[^\]]*\]@?")
WEIRD_AT = [
    re.compile(r"(?i)www\d+[a-z0-9]*@"),
    re.compile(r"(?i)\b98T\s*@"),
    re.compile(r"(?i)\bLTX\s*@"),
    re.compile(r"(?i)\b(?:www|ww)\.?98T\.la\s*@?"),
    re.compile(r"(?i)\bwww\.98Tang\.COM@"),
]
SUREN_DIC = {
    "SHN-": "116", "GANA": "200", "CUTE-": "229", "LUXU": "259", "ARA-": "261",
    "DCV-": "277", "EWDX": "299", "MAAN": "300", "MIUM": "300", "NTK-": "300",
    "KIRAY-": "314", "KJO-": "326", "NAMA-": "332", "KNB-": "336", "SIMM-": "345",
    "NTR-": "348", "JAC-": "390", "INST": "413", "SRYA": "417", "SUKE-": "428",
    "MFC-": "435", "HHH-": "451", "TEN-": "459", "MLA-": "476", "SGK-": "483",
    "GCB-": "485", "SEI-": "502", "STCV": "529", "MY-": "292", "ICHK": "368",
}

FLAB_RE = re.compile(
    r"(?i)FLAB[-_ ]?(\d{3})[-_ ]+((?:\d{1,2}\.){2,4}\d{2,3})[-_ ]+((?:\d{1,2}\.){2,4}\d{2,3})"
)
FC2_RE = re.compile(r"(?i)FC2[-_ ]?(?:PPV[-_ ]*)?(\d{5,})")
XXX_RE = re.compile(r"(?i)XXX-AV-\d{4,}")
MKY_RE = re.compile(r"(?i)MKY-[A-Z]+-\d{3,}")
HEYZO_RE = re.compile(r"(?i)HEYZO(?:[-_ ]?HD)?[-_ ]?(\d{3,})")
H4610_RE = re.compile(r"(?i)(H4610|C0930|H0930)-[A-Z]+\d{3,}")
S2M_RE = re.compile(r"(?i)S2M[BD]*-\d{3,}")
MCB_RE = re.compile(r"(?i)MCB3D[BD]*-\d{2,}")
T28_RE = re.compile(r"(?i)T28[-_ ]?(\d{3,})")
TH101_RE = re.compile(r"(?i)TH101-\d{3,}-\d{5,}")
DMM_CONCAT_RE = re.compile(r"([A-Z]{2,})00(\d{3})")
AMATEUR_RE = re.compile(r"(?<![A-Z0-9-])(\d{2,4}[A-Z]{2,}-\d{2,5})")
SIX_DIGIT_RE = re.compile(r"(?<!\d)(\d{6})[-_](\d{2,4})(?!\d)")
CATALOG_RE = re.compile(r"([A-Z]{2,})-(\d{2,5})")
CONCAT_RE = re.compile(r"([A-Z]{2,})(\d{2,5})")
PART_RE = re.compile(r"(?i)(?:part|cd|hhb|ep)[-_ .]?0?([1-9])(?![0-9A-Z])")
EP_TAIL_RE = re.compile(r"(?i)^\s*[-_ .]?\s*(?:EP|PART|CD|HHB)[-_ .]?0?([1-9])(?![0-9A-Z])")
NUM_TAIL_RE = re.compile(r"^[-_](\d{1,2})(?![0-9A-Z])")

# 番号后的尾标（MDx 标准命名规范 v1）。
# - C / CH：字幕属性，输出 `-C`
# - U / UC / CU：无码破解属性，UC 同时带字幕
# - LTX：LTX 版本标记，mosaic 优先级最高
# - Z：保留在番号本体
# - V / R / B / S / E：无属性语义，作为噪声忽略，不进入番号/目标名
_TOKEN_NAMES = ("UC", "CU", "CH", "LTX", "HACK", "UMR", "C", "U", "Z")
_TOKEN_SET = set(_TOKEN_NAMES)
_LEAD_TOKEN_RE = re.compile(r"(?i)^([-_. ]*)(" + "|".join(_TOKEN_NAMES) + r")(?![A-Z0-9])")

_LTX_TEXT_RE = re.compile(r"(?<![A-Z0-9])LTX(?![A-Z0-9])", re.I)
_CRACKED_TEXT_RE = re.compile(r"破解|克破|(?<![A-Z0-9])(?:UMR|HACK|CRACKED)(?![A-Z0-9])", re.I)
_LEAKED_TEXT_RE = re.compile(r"流出|(?<![A-Z0-9])(?:LEAKED|LEAK)(?![A-Z0-9])", re.I)
_UNCENSORED_TEXT_RE = re.compile(r"无码|無碼|無修正|(?<![A-Z0-9])UNCENSORED(?![A-Z0-9])", re.I)
_YOUMA_TEXT_RE = re.compile(r"有码|有碼|(?<![A-Z0-9])CENSORED(?![A-Z0-9])", re.I)
_SUBTITLE_TEXT_RE = re.compile(r"字幕|中字|中文")
VERSION_FLAGS = ("ltx", "cracked", "leaked", "uncensored", "youma")

# 国产识别（参考 MDCx 的路径/番号规则，独立重写并收敛误判范围）。
# - 关键词按完整原始文件名或 source_root 以下目录链匹配；
# - 番号前缀保留 MD 4 位以上限制，避免 MDS-807/MDON-079 等 3 位日系番号误判；
# - 只决定顶层分类，不改变版本档位/mosaic/目标名。
DOMESTIC_DIR = "国产"
_DOMESTIC_TEXT_KEYWORDS = (
    "国产", "國產", "麻豆", "传媒", "傳媒", "皇家华人", "皇家華人",
    "精东", "精東", "猫爪影像", "貓爪影像", "导演系列", "導演系列",
)
_DOMESTIC_TOKEN_RE = re.compile(
    r"(?i)(?<![A-Z0-9])(?:MDWP|MMZ|MXJ|MLT|MSM|LAA|91CM|91MS|SWAG)(?![A-Z0-9])"
)
_DOMESTIC_MD_RE = re.compile(r"(?i)(?<![A-Z])MD[A-Z-]*\d{4,}")
_DOMESTIC_MKY_RE = re.compile(r"(?i)^MKY-[A-Z]+-\d{3,}$")
_DOMESTIC_91_RE = re.compile(r"(?i)^91(?:CM|MS)-\d{2,}$")
_DOMESTIC_SHORT_PREFIX_RE = re.compile(r"(?i)^(?:MMZ|MXJ|MLT|MSM|LAA)-\d{2,}$")


def detect_domestic_hints(number: str = "", filename: str = "", parent_name: str = "",
                         source_dirs: list[str] | tuple[str, ...] | None = None) -> tuple[bool, list[str]]:
    """按离线规则识别国产线索，返回 `(is_domestic, reasons)`。

    `filename` 传原始文件名（或已清理的文件名 stem）；`source_dirs` 为 source_root 以下
    到该文件直接父目录的目录名链（由外到内）。FC2 顶层优先级不在此处处理。
    """
    reasons: list[str] = []
    n = str(number or "").strip()
    upper = n.upper()
    if n:
        if "MDVR" not in upper and _DOMESTIC_MD_RE.search(n):
            reasons.append("number:MD")
        if _DOMESTIC_MKY_RE.match(n):
            reasons.append("number:MKY")
        if _DOMESTIC_91_RE.match(n):
            reasons.append("number:91CM/91MS")
        if _DOMESTIC_SHORT_PREFIX_RE.match(n):
            reasons.append("number:domestic_prefix")

    texts: list[tuple[str, str]] = []
    if filename:
        texts.append(("filename", str(filename)))
    if parent_name:
        texts.append(("parent", str(parent_name)))
    for d in source_dirs or []:
        if d:
            texts.append(("source_dir", str(d)))
    for origin, text in texts:
        for kw in _DOMESTIC_TEXT_KEYWORDS:
            if kw in text:
                reasons.append(f"{origin}:kw:{kw}")
        for m in _DOMESTIC_TOKEN_RE.finditer(text):
            reasons.append(f"{origin}:token:{m.group(0).upper()}")
    # 去重且保持稳定顺序
    uniq = list(dict.fromkeys(reasons))
    return bool(uniq), uniq

ILLEGAL_FOLDER_CHARS = re.compile(r'[<>:"/\\|?*]')


def _new_attrs() -> dict:
    return {"subtitle": False, "cracked": False, "leaked": False, "uncensored": False,
            "youma": False, "ltx": False}


def has_version_marker(attrs: dict | None) -> bool:
    """文本是否显式标注了任一版本属性（不含字幕、不含番号表推断）。"""
    attrs = attrs or {}
    return any(bool(attrs.get(k)) for k in VERSION_FLAGS)


def version_tier_from_attrs(attrs: dict | None) -> int:
    """五档版本优先级数值：LTX=5 > 破解=4 > 流出=3 > 无码=2 > 有码=1。"""
    attrs = attrs or {}
    if attrs.get("ltx"):
        return 5
    if attrs.get("cracked"):
        return 4
    if attrs.get("leaked"):
        return 3
    if attrs.get("uncensored"):
        return 2
    return 1


def version_tier_from_mosaic(mosaic: str | None) -> int:
    """从 mosaic 字段反推版本档位（兼容历史库/旧文件名）。"""
    m = str(mosaic or "")
    if "-LTX" in m:
        return 5
    if "-破解" in m:
        return 4
    if "-流出" in m:
        return 3
    if "-无码" in m:
        return 2
    return 1


def version_label_from_tier(tier: int) -> str:
    return {5: "ltx", 4: "cracked", 3: "leaked", 2: "uncensored"}.get(int(tier or 0), "youma")


def number_key(number: str) -> str:
    """内部番号归一键：「系列 + 数字值」，如 `259LUXU-0254` / `LUXU-254` → `LUXU-254`。

    - 去空白转大写，按最后一个 `-` 或 `_` 拆左右两段；右段必须全数字，左段去开头数字前缀后
      须为以字母开头的字母数字/连字符段（如 `259LUXU`→`LUXU`、`91CM`→`CM`、`T28`→`T28`）。
    - 左段全数字（如 `120115_318`）或非标准分隔格式回退大写原串；纯数字/空串原样返回。
    - 无分隔的拼接写法（如 `abp146`）先借 `parse_media_name` 补分隔再按同一规则归一。
    """
    s = re.sub(r"\s+", "", str(number or "")).upper()
    if not s or s.isdigit():
        return s
    sep = max(s.rfind("-"), s.rfind("_"))
    if sep < 0:
        if re.fullmatch(r"(?:\d+)?[A-Z]{2,}\d+", s):
            parsed = parse_media_name(f"{s}.mp4") or {}
            pn = str(parsed.get("number") or "").strip().upper()
            if pn and pn != s:
                return number_key(pn)
        return s
    left, right = s[:sep], s[sep + 1:]
    if not right.isdigit():
        return s
    series = re.sub(r"^\d+", "", left)
    if not series or not re.fullmatch(r"[A-Z][A-Z0-9-]*", series):
        return s
    return f"{series}-{int(right)}"


def content_key(number, extra=None, part=None) -> str:
    """判重身份键：归一番号（number_key）+ extra(FLAB 片段) + 分集 part；number 为空返回 ''。"""
    n = "" if number in (None, "") else number_key(str(number))
    if not n:
        return ""
    p = None if part in (None, "") else (int(part) if str(part).isdigit() else str(part))
    return f"{n}|{str(extra or '')}|{'' if p is None else p}"


def _consume_token(tok: str, sep: str, attrs: dict, version_parts: list[str]):
    """应用一个 ASCII 尾标；Z 保留到番号本体（无其它无语义版本尾标）。"""
    tok = tok.upper()
    if tok == "UC" or tok == "CU":
        attrs["cracked"] = True
        attrs["subtitle"] = True
    elif tok == "U":
        attrs["cracked"] = True
    elif tok in ("C", "CH"):
        attrs["subtitle"] = True
    elif tok == "LTX":
        attrs["ltx"] = True
    elif tok in ("HACK", "UMR"):
        attrs["cracked"] = True
    elif tok == "Z":
        # Z：保留在番号本体（IBW-518Z / ABC-123Z）。
        if sep == "" and not version_parts:
            version_parts.append(tok)
        else:
            version_parts.append("-" + tok)


def _scan_suffix_tokens(s: str, pos: int):
    """从番号匹配结束位置解析尾部属性词。

    返回 (attrs, version_tail, consumed_end)。优先解析紧跟番号的连续尾标
    （`-C-cd2`、`-U-LTX`、`IPZZ-081C`）；若尾部不是紧跟尾标，则再看文件名末尾的
    连续尾标（兼容 `标题-C`、`标题 - [有码][1080P]-U-LTX`）。V/R/B/S/E 不参与解析，
    例如 `START-227v` 会按 `START-227` 处理。
    """
    attrs = _new_attrs()
    version_parts: list[str] = []
    cur = pos
    consumed = False
    while True:
        m = _LEAD_TOKEN_RE.match(s[cur:])
        if not m:
            break
        sep, tok = m.group(1), m.group(2)
        _consume_token(tok, sep, attrs, version_parts)
        cur += m.end()
        consumed = True
    if consumed:
        return attrs, "".join(version_parts), cur

    # 尾部不是紧邻番号的尾标时，从字符串末尾向前找连续 ASCII 尾标。
    tail = s[pos:].strip(" -_.")
    chunks = re.split(r"[-_.\s]+", tail) if tail else []
    tokens: list[str] = []
    while chunks and chunks[-1].upper() in _TOKEN_SET:
        tokens.append(chunks.pop().upper())
    for tok in reversed(tokens):
        _consume_token(tok, "-", attrs, version_parts)
    return attrs, "".join(version_parts), pos


def _detect_text_attrs(s: str, attrs: dict):
    """从标题/说明等全文本检测版本属性关键词。"""
    if _LTX_TEXT_RE.search(s):
        attrs["ltx"] = True
    if _CRACKED_TEXT_RE.search(s):
        attrs["cracked"] = True
    if _LEAKED_TEXT_RE.search(s):
        attrs["leaked"] = True
    if _UNCENSORED_TEXT_RE.search(s):
        attrs["uncensored"] = True
    if _YOUMA_TEXT_RE.search(s):
        attrs["youma"] = True
    if _SUBTITLE_TEXT_RE.search(s):
        attrs["subtitle"] = True


def _mosaic_suffix(attrs: dict) -> str:
    """`{mosaic}` 优先级：LTX > 无码破解 > 无码流出 > 无码 > 有码。

    按用户拍板：LTX=-LTX、破解=-破解、流出=-流出、无码=-无码、有码=""
    。
    """
    if attrs.get("ltx"):
        return "-LTX"
    if attrs.get("cracked"):
        return "-破解"
    if attrs.get("leaked"):
        return "-流出"
    if attrs.get("uncensored"):
        return "-无码"
    return ""


def target_stem(
    number: str,
    *,
    mosaic: str = "",
    resolution: str | None = None,
    subtitle: bool = False,
    extra: str | None = None,
) -> str:
    """命名主名（不含分集号与扩展名）：`<number>[_extra][mosaic][-分辨率][-C]`。"""
    base = f"{number}_{extra}" if extra else number
    res = f"-{resolution}" if resolution else ""
    return base + (mosaic or "") + res + ("-C" if subtitle else "")


def build_variant_key(
    number: str,
    extra: str | None,
    mosaic: str,
    subtitle: bool,
    resolution: str | None = None,
) -> str:
    """同番号同属性重复分组键：番号|extra|mosaic|-C|分辨率。"""
    subtitle_suffix = "-C" if subtitle else ""
    return f"{number}|{extra or ''}|{mosaic}|{subtitle_suffix}|{resolution or ''}"


def format_target_name(
    number: str,
    ext: str,
    *,
    ltx_suffix: bool = False,
    part: int | None = None,
    extra: str | None = None,
    resolution: str | None = None,
    subtitle: bool = False,
    cracked: bool = False,
    leaked: bool = False,
    uncensored: bool = False,
    ltx: bool = False,
) -> str:
    """按 MDx 标准命名规范拼目标名：`<number>[mosaic][-分辨率][-C][-cd<part>].<ext>`。

    ltx_suffix=True 表示该来源启用 LTX（等价于 ltx=True，输出 `-LTX`）。
    `extra` 仅 FLAB 起止时间等特殊片段使用，保留在番号与属性后缀之间。
    分辨率只传入 8K/4K/1080P/720P；其他分辨率传 None（仅记录在探测缓存/计划行）。
    """
    attrs = {
        "ltx": bool(ltx or ltx_suffix),
        "cracked": bool(cracked),
        "leaked": bool(leaked),
        "uncensored": bool(uncensored),
        "subtitle": bool(subtitle),
    }
    name = target_stem(
        number, mosaic=_mosaic_suffix(attrs), resolution=resolution,
        subtitle=subtitle, extra=extra,
    )
    if part:
        name += f"-cd{int(part)}"
    return name + ext


def split_ext(name: str):
    m = re.search(r"(?i)(\.[a-z0-9]{2,6})$", name)
    if m and m.group(1).lower() in VALID_EXTS:
        return name[: m.start()], m.group(1).lower()
    # 兼容扩展名后误附带 " LTX" 的命名，如 xxx.mp4 LTX
    m = re.search(r"(?i)(\.[a-z0-9]{2,6})\s+LTX\s*$", name)
    if m and m.group(1).lower() in VALID_EXTS:
        return name[: m.start()], m.group(1).lower()
    return None, None


def strip_ads(s: str) -> str:
    s = unicodedata.normalize("NFC", s)
    prev = None
    while prev != s:
        prev = s
        s = URL_AT.sub("", s)
        s = DOMAIN_AT.sub("", s)
        for rx in WEIRD_AT:
            s = rx.sub("", s)
        s = s.strip()
    return s


def apply_suren_prefix(num: str) -> str:
    for key, prefix in SUREN_DIC.items():
        if num.startswith(key):
            return prefix + num
    return num


def extract_part(s: str, match_end: int):
    """从番号后缀提取分集号：支持 -1 / _2 / -EP2 / -CD1 / -part1 等规格。"""
    tail = s[match_end:]
    m = EP_TAIL_RE.search(tail) or NUM_TAIL_RE.search(tail)
    if m:
        return int(m.group(1))
    m = PART_RE.search(s)
    return int(m.group(1)) if m else None


CD_MARK_RE = re.compile(r"(?:^|[-_])(?:cd\d+)(?=[-_.]|$)", re.I)


def _make_result(
    base: str,
    s: str,
    match_end: int,
    ext: str,
    kind: str,
    *,
    ltx_suffix: bool,
    forced_version: str | None = None,
    part: int | None = None,
    extra: str | None = None,
    parent_name: str = "",
    source_dirs: list[str] | tuple[str, ...] | None = None,
) -> dict:
    attrs, version_tail, end = _scan_suffix_tokens(s, match_end)
    _detect_text_attrs(s, attrs)
    filename_has_version = has_version_marker(attrs)
    version_source = "filename" if filename_has_version else "default"
    # 文件名没有任何版本标注时，才回退到直接父目录名的版本标注（不改字幕）。
    if not filename_has_version and parent_name:
        parent_attrs = _new_attrs()
        _detect_text_attrs(str(parent_name), parent_attrs)
        if has_version_marker(parent_attrs):
            for k in VERSION_FLAGS:
                attrs[k] = bool(attrs.get(k) or parent_attrs.get(k))
            version_source = "parent"
    if ltx_suffix:
        attrs["ltx"] = True
        if not filename_has_version:
            version_source = "source_folder"
    number = base + version_tail
    if is_uncensored_number(number):
        attrs["uncensored"] = True
        if version_source == "default":
            version_source = "number"
    # 用户显式指定的文件夹版本规则优先级最高：覆盖文件名/父目录/番号表版本，
    # 但保留字幕、分辨率、番号、分集等属性。旧 ltx_suffix 等价于强制 LTX。
    effective_forced = forced_version or ("LTX" if ltx_suffix else None)
    if effective_forced:
        label = normalize_folder_version(effective_forced)
        for k in VERSION_FLAGS:
            attrs[k] = False
        forced_map = {
            "LTX": "ltx", "破解": "cracked", "流出": "leaked",
            "无码": "uncensored", "有码": "youma",
        }
        attrs[forced_map[label]] = True
        version_source = "folder_rule"
    if part is None:
        part = extract_part(s, end) if extra is None else None
        if part and kind in ("catalog", "concat", "amateur", "dmm_concat", "fc2"):
            kind = kind + "_part"
    mosaic = _mosaic_suffix(attrs)
    tier = version_tier_from_attrs(attrs)
    label = version_label_from_tier(tier)
    if version_source == "default":
        # 文件名/父目录/番号表/文件夹规则均未提供任何版本线索：标记为未知版本（不再默认当作有码）。
        # 档位保持最低档 1，不影响同番号择优比较；分类仍按 resolve_category 归入 其他/<番号族>。
        label = "unknown"
    domestic, domestic_reasons = detect_domestic_hints(
        number=number, filename=s, parent_name=parent_name, source_dirs=source_dirs,
    )
    target = format_target_name(
        number, ext, ltx_suffix=bool(attrs["ltx"]), part=part, extra=extra,
        subtitle=bool(attrs["subtitle"]), cracked=bool(attrs["cracked"]),
        leaked=bool(attrs["leaked"]), uncensored=bool(attrs["uncensored"]),
        ltx=bool(attrs["ltx"]),
    )
    variant_key = build_variant_key(number, extra, mosaic, bool(attrs["subtitle"]))
    return {
        "number": number,
        "target_name": target,
        "kind": kind,
        "part": part,
        "extra": extra,
        "mosaic": mosaic,
        "resolution": None,
        "subtitle": bool(attrs["subtitle"]),
        "subtitle_from_name": bool(attrs["subtitle"]),
        "version_suffix": version_tail,
        "variant_key": variant_key,
        "version_tier": tier,
        "version_label": label,
        "version_source": version_source,
        "attributes": attrs,
        "domestic": domestic,
        "domestic_reasons": domestic_reasons,
    }


def parse_media_name(orig_name: str, ltx_suffix: bool = False, parent_name: str = "",
                     source_dirs: list[str] | tuple[str, ...] | None = None,
                     forced_version: str | None = None) -> dict:
    """解析媒体文件名，返回番号本体、属性、版本档位与目标名。

    `forced_version` 为显式文件夹版本规则（LTX/破解/流出/无码/有码），优先级最高，
    覆盖文件名/父目录/番号表推断的版本属性，但保留字幕与分辨率等非版本属性；
    `ltx_suffix=True` 保留兼容，等价于 `forced_version="LTX"`。
    未指定规则时：文件名自身带版本标注优先；文件名无任何版本标注才回退直接父目录名；
    字幕始终不看父目录。若番号命中第三方无码番号表，且未指定更高版本（LTX/破解/流出），按无码档处理。
    `source_dirs` 为 source_root 以下目录链，参与国产分类识别（不参与版本属性判断）。
    """
    stem, ext = split_ext(orig_name)
    if stem is None:
        return {"number": None, "target_name": None, "kind": "unsupported_ext", "part": None,
                "extra": None, "mosaic": "", "resolution": None, "subtitle": False,
                "subtitle_from_name": False, "version_suffix": "",
                "variant_key": None, "attributes": _new_attrs(), "version_tier": 1,
                "version_label": "unknown", "version_source": "default",
                "domestic": False, "domestic_reasons": []}

    s = strip_ads(stem)
    s = s.replace("@", " ").strip()
    upper = s.upper()
    kw: dict[str, Any] = {"ltx_suffix": ltx_suffix, "forced_version": forced_version,
                          "parent_name": parent_name, "source_dirs": source_dirs}

    # 1) FLAB 时间片段（优先于任何日期/番号规则）
    m = FLAB_RE.search(s)
    if m:
        base = f"FLAB-{m.group(1)}"
        return _make_result(base, s, m.end(), ext, "flab_clip",
                            extra=f"{m.group(2)}-{m.group(3)}", **kw)

    # 2) FC2
    m = FC2_RE.search(s)
    if m:
        return _make_result(f"FC2-{m.group(1)}", s, m.end(), ext, "fc2", **kw)

    # 3) 其他特例族
    for rx, kind in ((XXX_RE, "xxx"), (MKY_RE, "mky"), (H4610_RE, "h4610"), (S2M_RE, "s2m"), (MCB_RE, "mcb")):
        m = rx.search(s)
        if m:
            return _make_result(m.group(0).upper(), s, m.end(), ext, kind, **kw)
    m = HEYZO_RE.search(s)
    if m:
        return _make_result(f"HEYZO-{m.group(1)}", s, m.end(), ext, "heyzo", **kw)
    m = TH101_RE.search(s)
    if m:
        return _make_result(m.group(0).lower(), s, m.end(), ext, "th101", **kw)
    m = T28_RE.search(s)
    if m:
        return _make_result(f"T28-{m.group(1)}", s, m.end(), ext, "t28", **kw)

    # 4) DMM 连写补零（sivr00512 -> SIVR-512）
    m = DMM_CONCAT_RE.search(upper)
    if m:
        return _make_result(f"{m.group(1)}-{m.group(2)}", upper, m.end(), ext, "dmm_concat", **kw)

    # 5) 素人带数字前缀（259LUXU-1141 / 200GANA-3497 / 91CM-182 / 104DANDY-958）
    m = AMATEUR_RE.search(upper)
    if m:
        return _make_result(m.group(1), upper, m.end(), ext, "amateur", **kw)

    # 6) 六位数字无码号（120115_318）
    m = SIX_DIGIT_RE.search(s)
    if m:
        return _make_result(f"{m.group(1)}_{m.group(2)}", s, m.end(), ext, "six_digit", **kw)

    # 7) 标准番号（ABF-166 / 日期前缀SNIS-824 / cawd-906hhb）
    m = CATALOG_RE.search(upper)
    if m:
        base = apply_suren_prefix(f"{m.group(1)}-{m.group(2)}")
        return _make_result(base, upper, m.end(), ext, "catalog", **kw)

    # 8) 无连写番号（abp146 / jufd610hhb）
    m = CONCAT_RE.search(upper)
    if m:
        base = apply_suren_prefix(f"{m.group(1)}-{m.group(2)}")
        return _make_result(base, upper, m.end(), ext, "concat", **kw)

    return {"number": None, "target_name": None, "kind": "no_number", "part": None,
            "extra": None, "mosaic": "", "resolution": None, "subtitle": False,
            "subtitle_from_name": False, "version_suffix": "",
            "variant_key": None, "attributes": _new_attrs(), "version_tier": 1,
            "version_label": "unknown", "version_source": "default",
            "domestic": False, "domestic_reasons": []}


def extract_number_and_target(orig_name: str, ltx_suffix: bool = False, parent_name: str = "",
                              source_dirs: list[str] | tuple[str, ...] | None = None,
                              forced_version: str | None = None):
    """返回 (number, target_name, kind) 或 (None, None, reason)。"""
    r = parse_media_name(orig_name, ltx_suffix=ltx_suffix, parent_name=parent_name,
                         source_dirs=source_dirs, forced_version=forced_version)
    return r["number"], r["target_name"], r["kind"]


def series_prefix(number: str) -> str:
    """取 `其他` 分类下的番号族前缀：ABC-123→ABC、259LUXU-1141→259LUXU、FC2-123→FC2。"""
    n = str(number or "").strip()
    for sep in ("-", "_"):
        if sep in n:
            head = n.split(sep, 1)[0]
            if head:
                return head.upper()
    return n.upper()


def resolve_category(parsed: dict):
    """根据解析结果给出分类（2026-12-22 国产顶层分类加入后）。

    顶层顺序：FC2 优先（即使命中 LTX 来源也归 FC2，但文件仍保留 -LTX 属性）；
    其次 国产（覆盖 LTX / 破解 / 流出 / 无码 / 有码）→ LTX → 破解；
    其余归 `其他/<番号前缀>`。返回 `(category, hold_reason)`，当前不产生 hold_reason。
    """
    attrs = parsed.get("attributes") or {}
    kind = str(parsed.get("kind") or "")
    if kind == "fc2" or kind.startswith("fc2_"):
        return "FC2", None
    if parsed.get("domestic"):
        return DOMESTIC_DIR, None
    if attrs.get("ltx"):
        return "LTX", None
    if attrs.get("cracked"):
        return "破解", None
    return "其他", None


def folder_name_for(number: str, *, mosaic: str = "", subtitle: bool = False, **_: object) -> str:
    """目录模板（方案一）：`<number>[mosaic][-C]`。

    只把稳定的属性字段放进目录名：mosaic（-LTX/-破解/-流出/-无码）与字幕 -C；
    分辨率与分集号 -cdN 只留在文件名里，避免重探分辨率或分集导致目录反复改名。
    """
    return f"{number}{mosaic or ''}{'-C' if subtitle else ''}"


def number_match_keys(text: str) -> set[str]:
    """生成番号匹配键：统一基于 `number_key`（大写去空白原串、解析番号及其 `number_key`、`number_key(raw)`）。"""
    compact = re.sub(r"\s+", "", str(text or "")).upper()
    if not compact:
        return set()
    keys = {compact, number_key(compact)}
    parsed = parse_media_name(f"{compact}.mp4") or {}
    parsed_number = parsed.get("number")
    if parsed_number:
        pnum = str(parsed_number).upper()
        keys.add(pnum)
        keys.add(number_key(pnum))
    return keys


def numbers_match(a: str, b: str) -> bool:
    """两个番号写法是否匹配：number_match_keys 有交集即视为同一番号。"""
    keys_a = number_match_keys(a)
    keys_b = number_match_keys(b)
    return bool(keys_a and keys_b and (keys_a & keys_b))


def is_split_group(entries: list[dict]) -> bool:
    """CD 分集或 FLAB 时间片段视为同组，不按重复处理（兼容新 `-cdN` 与旧 `_CDN`）。"""
    for it in entries:
        if it.get("kind") == "flab_clip" or CD_MARK_RE.search(it.get("target_name") or ""):
            return True
    return False