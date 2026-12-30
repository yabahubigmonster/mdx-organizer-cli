"""配置与路径安全约束。"""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .secret_store import SecretStoreError, protect_secret, unprotect_secret

CONFIG_SCHEMA_VERSION = 2
DEFAULT_TEMP_ROOT = ""  # 旧版兼容字段；新配置不再要求或写入 temp_root，路径白名单为 source/dest/failed 三个根
DEFAULT_LTX_DIR_NAME = "LTX"
DEFAULT_FAILED_DIR_NAME = "识别失败"
CATEGORY_LTX = "LTX"
CATEGORY_FC2 = "FC2"
CATEGORY_DOMESTIC = "国产"
CATEGORY_CRACKED = "破解"
CATEGORY_OTHER = "其他"
CATEGORY_DIRS = (CATEGORY_FC2, CATEGORY_DOMESTIC, CATEGORY_LTX, CATEGORY_CRACKED, CATEGORY_OTHER)
DEFAULT_EXCLUDES: list[str] = []
# 固定广告小视频剔除阈值：恒定 50 MiB（50 * 1024 * 1024 字节），不可配置、不可关闭；
# 待整理目录中任何视频文件小于该值时直接 action=trash / reason=below_ad_threshold 剔除，
# 优先级高于番号解析、失败前缀、人工复核、同号分组、历史库、碰撞与规格探测。
AD_VIDEO_MAX_BYTES = 50 * 1024 * 1024
# 可选低阈值剔除（旧版语义）：默认 0（关闭）；配置值或单次 --below-gib 大于 0 时启用，
# 任何视频小于该值直接回收（reason=below_threshold）。已有配置中的显式值原样保留。
DEFAULT_THRESHOLD_BYTES = 0
DEFAULT_REQUEST_INTERVAL = 0.7
DEFAULT_WORKERS = 3
DEFAULT_DIR_SETTLE_SECONDS = 12.0
DEFAULT_REPORT_RETENTION = 0  # 0 表示全部保留；可按需改为 N（仅保留最近 N 次运行目录）
DEFAULT_HISTORY_DB = str(Path.home() / ".config" / "mdx-tool" / "mdx_history.sqlite3")
DEFAULT_SPEC_CACHE = str(Path.home() / ".config" / "mdx-tool" / "spec_cache.json")
DEFAULT_LOCAL_HISTORY_DB = str(Path.home() / ".config" / "mdx-tool" / "mdx_history_local.sqlite3")
DEFAULT_LOCAL_SPEC_CACHE = str(Path.home() / ".config" / "mdx-tool" / "spec_cache_local.json")
DEFAULT_LOCAL_RUNS_DIR = str(Path(__file__).resolve().parent.parent / "runs-local")
DEFAULT_PROBE_TIMEOUT_SECONDS = 60.0
FFPROBE_AUTO = "auto"
BUNDLED_FFPROBE_DIR = Path(__file__).resolve().parent.parent / "tools" / "ffprobe"
FOLDER_VERSION_LABELS = ("LTX", "破解", "流出", "无码", "有码")
NAMING_MODEL = "mdx-standard-v1"
PLAN_VERSION = 19
REPAIR_VERSION = 1
# 计划执行绑定字段：apply/repair 必须使用与生成计划时一致的这些配置。
EXECUTION_CONFIG_KEYS = (
    "naming_model", "backend", "source_root", "dest_root", "failed_root",
    "ltx_root", "category_dirs", "folder_version_rules",
    "exclude_names", "threshold_bytes", "history_db",
)
LEGACY_LTX_SOURCE_KEY = "ltx_source_folders"
_FOLDER_VERSION_ALIASES = {
    "ltx": "LTX", "破解": "破解", "cracked": "破解", "crack": "破解", "u": "破解",
    "流出": "流出", "leaked": "流出", "leak": "流出",
    "无码": "无码", "uncensored": "无码",
    "有码": "有码", "youma": "有码", "censored": "有码", "none": "有码",
}


def bundled_ffprobe_path() -> Path:
    """按当前系统返回内置 ffprobe 路径：Windows 用 ffprobe.exe，Linux/macOS 用 ffprobe。"""
    return BUNDLED_FFPROBE_DIR / ("ffprobe.exe" if os.name == "nt" else "ffprobe")


def _is_bundled_ffprobe_ref(text: str) -> bool:
    normalized = str(text or "").strip().replace("\\", "/").strip("/").lower()
    return normalized in (
        "auto", "bundled", "default",
        "tools/ffprobe/ffprobe.exe", "tools/ffprobe/ffprobe",
    )


def normalize_ffprobe_path(value) -> str:
    """把 auto/旧的内置引用统一为 auto；显式路径或命令名原样保留。"""
    text = str(value or "").strip()
    if _is_bundled_ffprobe_ref(text):
        return FFPROBE_AUTO
    return text


BUNDLED_FFPROBE_PATH = bundled_ffprobe_path()


class ConfigError(RuntimeError):
    pass


def parse_below_gib_bytes(value) -> int:
    """解析单次 --below-gib 参数为字节数：0 表示本次关闭；>0 按二进制 GiB 四舍五入。

    非法值（非数字、负数、NaN/Inf、正数但取整为 0 字节）抛 ConfigError。
    """
    try:
        gib = float(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ConfigError(
            f"--below-gib 非法：{value!r}（必须为 >= 0 的数字，单位 GiB）"
        ) from exc
    if math.isnan(gib) or math.isinf(gib) or gib < 0:
        raise ConfigError(f"--below-gib 非法：{value!r}（必须为 >= 0 的有限数字）")
    if gib == 0:
        return 0
    whole = int(round(gib * 1024 ** 3))
    if whole <= 0:
        raise ConfigError(f"--below-gib 过小：{value!r} GiB 换算后不足 1 字节")
    return whole


def is_drive_local_path(path: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:/", str(path or "").strip().replace("\\", "/")))


def _local_cmp(path: str) -> str:
    return str(path).casefold() if os.name == "nt" else str(path)


def is_local_path_under(path: str, root: str) -> bool:
    p = _local_cmp(path)
    r = _local_cmp(str(root).rstrip("/"))
    return p == r or p.startswith(r + "/")


def normalize_local_path(path: str, *, resolve_symlinks: bool = False) -> str:
    """规范本机绝对路径为 posix 分隔形式（Windows 如 ``C:/...``，POSIX 如 ``/...``）。

    拒绝空值、相对路径、``..`` 段、文件系统根目录和 UNC/网络路径。本地根目录应传
    ``resolve_symlinks=True`` 先解析符号链接；业务子路径默认只做词法规范化，避免把文件
    符号链接解析到根目录之外而丢失链接本体。
    """
    raw = str(path or "").strip()
    if not raw or "\x00" in raw:
        raise ConfigError("本地路径不能为空或包含空字符")
    if raw.startswith(("\\\\", "//")) or re.match(r"^\\\\[?]", raw):
        raise ConfigError(f"本地路径不支持 UNC/网络路径：{raw}")
    if any(seg == ".." for seg in raw.replace("\\", "/").split("/")):
        raise ConfigError(f"本地路径不允许包含 '..' 段：{raw}")
    p = Path(raw).expanduser()
    if p.drive.startswith("\\\\") or not p.is_absolute():
        raise ConfigError(f"本地路径必须是本机绝对路径（不能是 UNC 或相对路径）：{raw}")
    if p.parent == p:
        raise ConfigError(f"本地路径不能是文件系统根目录：{raw}")
    try:
        rp = p.resolve(strict=False) if resolve_symlinks else Path(os.path.normpath(str(p)))
    except OSError as exc:
        raise ConfigError(f"本地路径解析失败（{type(exc).__name__}）：{raw}") from exc
    s = rp.as_posix()
    if re.match(r"^[a-z]:/", s):
        s = s[0].upper() + s[1:]
    if s != "/" and not re.match(r"^[A-Za-z]:/$", s):
        s = s.rstrip("/")
    if s == "/" or re.match(r"^[A-Za-z]:/$", s):
        raise ConfigError(f"本地路径不能是文件系统根目录：{s}")
    return s


def normalize_folder_pattern(raw) -> str:
    """规范化文件夹规则模式：保留绝对路径前导 `/` 或盘符，去掉相对路径首尾 `/`。"""
    s = str(raw or "").strip().replace("\\", "/")
    if not s:
        return ""
    if s in ("*", "."):
        return s
    if is_drive_local_path(s):
        return normalize_local_path(s)
    if s.startswith("/"):
        return "/" + s.strip("/")
    return s.strip("/")


def folder_rule_match_keys(pattern: str, source_root: str, temp_root: str) -> set[str]:
    """返回规则可能指向的文件夹规范键集合，用于识别绝对/相对等价路径冲突。"""
    pat = normalize_folder_pattern(pattern)
    if not pat or pat in ("*", "."):
        return {pat.casefold()}
    if pat.startswith("/") or is_drive_local_path(pat):
        keys: set[str] = {"abs:" + pat.casefold()}
        try:
            p = (normalize_local_path(pat) if is_drive_local_path(pat) else norm_path(pat))
            p_cmp = _local_cmp(p).strip("/") if is_drive_local_path(p) else p.strip("/")
            sr_raw = norm_path(source_root or temp_root)
            tr_raw = norm_path(temp_root or source_root)
            sr = _local_cmp(sr_raw).strip("/")
            tr = _local_cmp(tr_raw).strip("/")
        except ConfigError:
            return keys
        for root in (sr, tr):
            if not root:
                continue
            if p_cmp == root:
                keys.add("rel:*")
            elif p_cmp.startswith(root + "/"):
                keys.add("rel:" + p_cmp[len(root) + 1:].casefold())
        return keys
    keys = {"rel:" + pat.casefold()}
    try:
        sr = norm_path(source_root or temp_root).strip("/")
        tr = norm_path(temp_root or source_root).strip("/")
    except ConfigError:
        return keys
    if sr and tr and sr.startswith(tr + "/"):
        prefix = sr[len(tr) + 1:].strip("/")
        if pat.casefold() == prefix.casefold():
            keys.add("rel:*")
        elif pat.casefold().startswith(prefix.casefold() + "/"):
            keys.add("rel:" + pat[len(prefix) + 1:].casefold())
    return keys


def normalize_folder_version(raw) -> str:
    label = str(raw or "").strip()
    key = label.casefold()
    if key in _FOLDER_VERSION_ALIASES:
        return _FOLDER_VERSION_ALIASES[key]
    if label in FOLDER_VERSION_LABELS:
        return label
    raise ConfigError(
        f"无效的文件夹版本规则：{raw!r}（可选：{'/'.join(FOLDER_VERSION_LABELS)}）"
    )


def parse_folder_version_rules(raw) -> list[dict]:
    """解析通用文件夹→版本规则，支持 list[dict]、dict 映射或 JSON 字符串。"""
    if raw in (None, ""):
        items: list = []
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            decoded = json.loads(text)
        except Exception as exc:
            raise ConfigError(f"folder_version_rules 不是有效 JSON：{exc}") from exc
        return parse_folder_version_rules(decoded)
    elif isinstance(raw, dict):
        items = [{"folder": k, "version": v} for k, v in raw.items()]
    elif isinstance(raw, list):
        items = raw
    else:
        raise ConfigError("folder_version_rules 必须是规则列表或 {文件夹: 版本} 对象")

    out: list[dict] = []
    seen: dict[str, str] = {}
    for idx, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise ConfigError(f"folder_version_rules 第 {idx} 项必须是对象")
        folder = normalize_folder_pattern(item.get("folder", item.get("path", "")))
        if not folder:
            raise ConfigError(f"folder_version_rules 第 {idx} 项缺少 folder")
        version = normalize_folder_version(item.get("version"))
        key = folder.casefold()
        if key in seen and seen[key] != version:
            raise ConfigError(f"folder_version_rules 中文件夹规则冲突：{folder}（{seen[key]} / {version}）")
        if key not in seen:
            seen[key] = version
            out.append({"folder": folder, "version": version})
    return out


CONFIG_ENV_NAMES = ("MDX_TOOL_CONFIG", "FH_TOOL_CONFIG", "LTX_TOOL_CONFIG")


def default_config_path() -> Path:
    """默认配置路径。"""
    return Path.home() / ".config" / "mdx-tool" / "config.json"


def explicit_config_path(config_path: str | None = None) -> Path | None:
    """显式 --config 或配置路径环境变量优先。"""
    if config_path:
        return Path(config_path).expanduser()
    for n in CONFIG_ENV_NAMES:
        v = os.environ.get(n)
        if v not in (None, ""):
            return Path(v).expanduser()
    return None


def resolve_config_path(config_path: str | None = None) -> Path:
    explicit = explicit_config_path(config_path)
    if explicit is not None:
        return explicit
    return default_config_path()


def read_config_document(path: Path) -> dict:
    if not path.exists():
        raise ConfigError(f"配置文件不存在：{path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        raise ConfigError(f"读取配置失败 {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("配置文件顶层必须是对象")
    return raw


def _write_private_text(path: Path, text: str) -> None:
    """写入可能含 token 的文件；POSIX 下从创建起即为 0600，Windows 不调用 chmod。"""
    if os.name != "posix":
        path.write_text(text, encoding="utf-8")
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(str(path), flags, 0o600)
    try:
        try:
            fchmod = getattr(os, "fchmod", None)
            if fchmod is not None:
                fchmod(fd, 0o600)
        except OSError:
            pass
        fh = os.fdopen(fd, "w", encoding="utf-8")
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    with fh:
        fh.write(text)


def _chmod_private(path: Path) -> None:
    if os.name != "posix":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def config_document_version(doc: dict) -> int:
    """返回配置文档版本：缺省视为 v1；超出当前支持范围直接报错。"""
    raw = doc.get("config_version")
    if raw in (None, ""):
        return 1
    try:
        version = int(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"config_version 非法：{raw!r}") from exc
    if version < 1 or version > CONFIG_SCHEMA_VERSION:
        raise ConfigError(
            f"不支持的配置版本：{version}（当前程序支持到 v{CONFIG_SCHEMA_VERSION}，请升级工具）"
        )
    return version


def _legacy_ltx_source_entries(value) -> list[str]:
    """解析已移除的旧字段 ltx_source_folders 中的非空文件夹项（用于报错与迁移指引）。

    空值（None、空串、空列表、只含空字符串项）返回空列表，视为无意义旧残留。
    """
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                decoded = json.loads(text)
            except Exception:
                return [text]
            if isinstance(decoded, list):
                return [str(x).strip() for x in decoded if str(x).strip()]
        return [x.strip() for x in text.split(",") if x.strip()]
    if isinstance(value, (list, tuple, set)):
        return [x.strip() for x in value if isinstance(x, str) and x.strip()]
    if isinstance(value, dict):
        keys = [str(k).strip() for k in value if str(k).strip()]
        return keys or [str(value)]
    text = str(value).strip()
    return [text] if text else []


def _reject_legacy_ltx_sources(raw: dict) -> None:
    """旧字段 ltx_source_folders 已移除：非空时报错并给出迁移指引，空残留忽略。"""
    entries = _legacy_ltx_source_entries(raw.get(LEGACY_LTX_SOURCE_KEY))
    if not entries:
        return
    names = "、".join(entries)
    commands = "；".join(f'folder-rule add "{name}" --version LTX' for name in entries)
    raise ConfigError(
        f"配置中的旧字段 {LEGACY_LTX_SOURCE_KEY} 已移除（检测到：{names}），不再生效。"
        f'请迁移到 folder_version_rules：folder-rule add "<文件夹>" --version LTX'
        f"（例如：{commands}）"
    )


def _drop_empty_legacy_ltx_sources(section: dict) -> None:
    """保存配置时清理空值旧字段残留；非空旧字段保留，由加载校验报错拦截。"""
    if not isinstance(section, dict) or LEGACY_LTX_SOURCE_KEY not in section:
        return
    if not _legacy_ltx_source_entries(section.get(LEGACY_LTX_SOURCE_KEY)):
        section.pop(LEGACY_LTX_SOURCE_KEY, None)


def _drop_removed_local_trash(section: dict) -> None:
    """清理已移除的 local_trash_dir 残留（删除已改走系统回收站，不再支持自建回收目录）。"""
    if isinstance(section, dict):
        section.pop("local_trash_dir", None)


def _migrate_doc(doc: dict) -> dict:
    """集中式配置迁移入口：按 config_version 分派，返回升级后的文档。

    - v1（无 config_version，可能含明文 token）→ v2：读取时继续兼容明文 token；
      保存时由 ``_encrypt_section_tokens`` 把明文 token 加密为 token_enc 并删除明文。
    - 旧字段 ltx_source_folders 已移除：保存时清理顶层与 profiles 各段中的空值残留，
      非空残留保留并在加载校验时报错，提示迁移到 folder_version_rules。
    - 已移除的 local_trash_dir：读取时按未知字段忽略，保存时从顶层与 profiles 清理。
    - 未来正式版新增版本时在此追加迁移分支，旧配置无需重建。
    """
    version = config_document_version(doc)
    if version < 2:
        # v1 -> v2：令牌字段转换在保存/备份渲染阶段统一完成，避免重复加密。
        pass
    _drop_empty_legacy_ltx_sources(doc)
    _drop_removed_local_trash(doc)
    profiles = doc.get("profiles")
    if isinstance(profiles, dict):
        for prof_data in profiles.values():
            _drop_empty_legacy_ltx_sources(prof_data)
            _drop_removed_local_trash(prof_data)
    doc["config_version"] = CONFIG_SCHEMA_VERSION
    return doc


_TOKEN_SECRET_FIELDS = (("token", "token_enc"), ("tgto_token", "tgto_token_enc"))


def _encrypt_section_tokens(section: dict) -> None:
    """把配置段中的明文 token / tgto_token 加密成 *_enc 并删除明文字段。"""
    if not isinstance(section, dict):
        return
    for plain_key, enc_key in _TOKEN_SECRET_FIELDS:
        existing_enc = section.get(enc_key)
        plain = section.pop(plain_key, None)
        if isinstance(existing_enc, str) and existing_enc:
            continue  # 已有密文保持不变
        if isinstance(plain, str) and plain != "":
            try:
                section[enc_key] = protect_secret(plain)
            except SecretStoreError as exc:
                raise ConfigError(str(exc)) from exc


def prepare_config_document(data: dict) -> dict:
    """深拷贝并升级待保存配置：写入 config_version、加密所有层级的明文 token。

    不校验目录/规则语义；仅做 JSON 深拷贝与令牌字段转换。内存中的待保存 dict
    可以仍是明文 token（如 config-init 构造的 data），落盘前统一在此转换。
    """
    if not isinstance(data, dict):
        raise ConfigError("配置文件顶层必须是对象")
    try:
        doc = json.loads(json.dumps(data, ensure_ascii=False))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"配置内容无法序列化为 JSON：{exc}") from exc
    _migrate_doc(doc)
    _encrypt_section_tokens(doc)
    profiles = doc.get("profiles")
    if isinstance(profiles, dict):
        for prof_data in profiles.values():
            _encrypt_section_tokens(prof_data)
    return doc


_TOKEN_FIELD_RE = re.compile(r'("(?:tgto_)?token"\s*:\s*)"(?:[^"\\]|\\.)*"')


def _scrub_plaintext_tokens(text: str) -> str:
    """兜底清洗任意文本中的 JSON 明文 token 字段（不触碰 token_enc）。"""
    return _TOKEN_FIELD_RE.sub(r'\1"***"', text)


def _render_backup_document(path: Path) -> str:
    """生成安全的配置备份文本：旧文件含明文 token 时先转换为加密版本再写入。"""
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
        raw = json.loads(raw_text)
    except Exception:
        try:
            raw_text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw_text = ""
        return _scrub_plaintext_tokens(raw_text)
    if isinstance(raw, dict):
        try:
            safe = prepare_config_document(raw)
            return json.dumps(safe, ensure_ascii=False, indent=2) + "\n"
        except ConfigError:
            pass
    return _scrub_plaintext_tokens(json.dumps(raw, ensure_ascii=False, indent=2) + "\n")


def save_config_document(path: Path, data: dict, profile: str | None = None) -> str:
    """校验后原子写入配置；变更前保留时间戳备份，返回备份路径。

    写盘前自动加密所有明文 token 为 token_enc（删除明文 token）、写入
    config_version；校验临时文件、最终文件与备份文件均不含明文 token。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    prepared = prepare_config_document(data)
    payload = json.dumps(prepared, ensure_ascii=False, indent=2) + "\n"
    tmp_check = path.with_name(path.name + ".validate.tmp")
    _write_private_text(tmp_check, payload)
    try:
        Config.load(str(tmp_check), profile=profile, use_env=False)
    finally:
        try:
            tmp_check.unlink()
        except OSError:
            pass
    backup = ""
    if path.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        bp = path.with_name(f"{path.name}.bak_{stamp}")
        idx = 1
        while bp.exists():
            bp = path.with_name(f"{path.name}.bak_{stamp}_{idx}")
            idx += 1
        _write_private_text(bp, _render_backup_document(path))
        _chmod_private(bp)
        backup = str(bp)
    tmp = path.with_name(path.name + ".tmp")
    _write_private_text(tmp, payload)
    tmp.replace(path)
    _chmod_private(path)
    return backup


def norm_path(path: str, *, local: bool | None = None) -> str:
    s = str(path or "").strip()
    use_local = is_drive_local_path(s) if local is None else bool(local)
    if use_local:
        return normalize_local_path(s)
    p = "/" + s.replace("\\", "/").strip("/")
    if ".." in p.split("/"):
        raise ConfigError(f"路径不允许包含 ..：{path}")
    return p if p != "/" else "/"


def _to_int(v, default: int) -> int:
    try:
        return int(v)
    except Exception:
        return default


def _to_float(v, default: float) -> float:
    try:
        return float(v)
    except Exception:
        return default


def _to_bool(v, default: bool = False) -> bool:
    if isinstance(v, bool):
        return v
    if v is None:
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    base_url: str = "http://127.0.0.1:5244"
    token: str = ""
    # 后端：openlist（默认，网盘模式）或 local（本机原生直连，不连 OpenList）
    backend: str = "openlist"
    temp_root: str = DEFAULT_TEMP_ROOT
    source_root: str = ""
    dest_root: str = ""
    # 识别失败/无法自动分档的视频收容目录；留空表示在原目录加失败原因前缀保留（下次整理凭前缀跳过，最终报告持续提示）
    failed_root: str = ""
    # 运行目录保留数量：0=全部保留，N>0=只保留最近 N 次（旧目录移入 runs/_recycle，不永久删除）
    report_retention: int = DEFAULT_REPORT_RETENTION
    ltx_dir_name: str = DEFAULT_LTX_DIR_NAME
    # 通用文件夹→版本规则：[{"folder": "...", "version": "LTX|破解|流出|无码|有码"}]
    folder_version_rules: list[dict] = field(default_factory=list)
    exclude_names: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDES))
    # 隐私模式：仅影响对话/CLI 输出，不参与计划执行指纹与云盘操作
    privacy: bool = False
    # 可选低阈值剔除阈值（字节；0=关闭）。固定广告小视频剔除见 AD_VIDEO_MAX_BYTES，不受此字段影响
    threshold_bytes: int = DEFAULT_THRESHOLD_BYTES
    request_interval: float = DEFAULT_REQUEST_INTERVAL
    workers: int = DEFAULT_WORKERS
    max_retries: int = 5
    runs_dir: str = ""
    profile: str = ""
    # 目录预创建后的沉降等待秒数（仅 apply 且确实新建了目录时等待）
    dir_settle_seconds: float = DEFAULT_DIR_SETTLE_SECONDS
    # 内部历史库路径；空字符串表示停用（直接构造 Config 的离线测试默认停用，Config.load 默认启用；
    # 配置文件中 off/none/false/0 或空串均表示显式停用，to_public_dict 停用态输出 off）
    history_db: str = ""
    # 规格探测（ffprobe）：只读探测分辨率与内封中文字幕，其他字段只缓存记录
    probe_specs: bool = True
    ffprobe_path: str = FFPROBE_AUTO
    probe_timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS
    # 规格缓存路径；空字符串表示不读写缓存（Config.load 默认 ~/.config/mdx-tool/spec_cache.json，off/空串停用）
    spec_cache: str = ""
    # TgtoDrive STRM 增量同步钩子（默认关闭；不进入 to_public_dict / 计划快照，避免影响计划兼容性与泄露令牌）
    tgto_sync_enabled: bool = False
    tgto_base_url: str = ""
    tgto_token: str = ""
    tgto_group_id: str = ""

    def _normalize_roots(self):
        """规范化并校验三个用户目录：source_root、dest_root、可选 failed_root。

        新配置不再使用 temp_root，只白名单这三个根及其子路径；三个根必须互不相同、
        不得互相嵌套。仅当旧调用只提供 temp_root（未提供 source/dest）时保留兼容模式。
        """
        raw_temp = str(self.temp_root or "").strip()
        self.temp_root = norm_path(raw_temp) if raw_temp else ""
        if self.temp_root == "/":
            raise ConfigError("temp_root 不允许为根目录 /")
        raw_src = str(self.source_root or "").strip()
        raw_dst = str(self.dest_root or "").strip()
        explicit_roots = bool(raw_src or raw_dst)
        if not explicit_roots and self.temp_root:
            # 旧配置/旧测试兼容：只给了 temp_root 时，源与目标同根。
            raw_src = raw_dst = self.temp_root
            self._legacy_same_root = True
        else:
            if not raw_src:
                raise ConfigError("必须显式指定待整理目录 source_root（由使用者指定，工具不会自动创建目录或应用默认目录）")
            if not raw_dst:
                raise ConfigError("必须显式指定已整理目录 dest_root（由使用者指定，工具不会自动创建目录或应用默认目录）")
            self._legacy_same_root = False
        src, dst = norm_path(raw_src), norm_path(raw_dst)
        if src == "/" or dst == "/":
            raise ConfigError("source_root / dest_root 不允许为根目录 /")
        raw_failed = str(self.failed_root or "").strip()
        if raw_failed.lower() in ("off", "none", "false", "0"):
            raw_failed = ""
        if raw_failed and not raw_failed.startswith("/"):
            if not self.temp_root:
                raise ConfigError("failed_root 必须是云盘内绝对路径（如 /media/识别失败）")
            raw_failed = f"{self.temp_root}/{raw_failed.strip('/')}"
        failed = norm_path(raw_failed) if raw_failed else ""
        if failed == "/":
            raise ConfigError("failed_root 不允许为根目录 /")
        if not self._legacy_same_root:
            roots = [("source_root", src), ("dest_root", dst)]
            if failed:
                roots.append(("failed_root", failed))
            for i in range(len(roots)):
                la, a = roots[i]
                for j in range(i + 1, len(roots)):
                    lb, b = roots[j]
                    if a == b:
                        raise ConfigError(f"{la} 与 {lb} 不能相同：{a}")
                    if a.startswith(b + "/") or b.startswith(a + "/"):
                        raise ConfigError(f"{la} 与 {lb} 不能互相嵌套：{a} / {b}")
        elif failed and (failed == src or failed.startswith(src + "/") or src.startswith(failed + "/")):
            raise ConfigError("failed_root 不能与 source_root/dest_root 相同或互相嵌套")
        self.source_root, self.dest_root, self.failed_root = src, dst, failed

    def _normalize_local_roots(self):
        self.temp_root = ""
        self._legacy_same_root = False
        raw_src = str(self.source_root or "").strip()
        raw_dst = str(self.dest_root or "").strip()
        raw_failed = str(self.failed_root or "").strip()
        if raw_failed.lower() in ("off", "none", "false", "0"):
            raw_failed = ""
        if not raw_src:
            raise ConfigError("本地模式必须显式指定 source_root 的本机绝对路径")
        if not raw_dst:
            raise ConfigError("本地模式必须显式指定 dest_root 的本机绝对路径")
        src = normalize_local_path(raw_src, resolve_symlinks=True)
        dst = normalize_local_path(raw_dst, resolve_symlinks=True)
        failed = normalize_local_path(raw_failed, resolve_symlinks=True) if raw_failed else ""
        self.source_root, self.dest_root, self.failed_root = src, dst, failed

        roots = [("source_root", src), ("dest_root", dst)]
        if failed:
            roots.append(("failed_root", failed))
        for i in range(len(roots)):
            la, a = roots[i]
            for j in range(i + 1, len(roots)):
                lb, b = roots[j]
                ac, bc = _local_cmp(a), _local_cmp(b)
                if ac == bc:
                    raise ConfigError(f"{la} 与 {lb} 不能相同：{a}")
                if ac.startswith(bc + "/") or bc.startswith(ac + "/"):
                    raise ConfigError(f"{la} 与 {lb} 不能互相嵌套：{a} / {b}")

    def __post_init__(self):
        self.backend = str(self.backend or "openlist").strip().lower()
        if self.backend not in ("openlist", "local"):
            raise ConfigError(f'非法的 backend：{self.backend!r}（只能是 "openlist" 或 "local"）')
        self.base_url = str(self.base_url or "").rstrip("/")
        if self.backend == "local":
            self._normalize_local_roots()
            # 本地直连永不携带或解析云盘凭据；限速与目录沉降对本地文件系统不生效
            self.base_url = ""
            self.token = ""
            self.request_interval = 0.0
            self.dir_settle_seconds = 0.0
        else:
            self._normalize_roots()
        self.ltx_dir_name = str(self.ltx_dir_name).strip("/")
        if not self.ltx_dir_name or "/" in self.ltx_dir_name:
            raise ConfigError("ltx_dir_name 非法")
        self.folder_version_rules = parse_folder_version_rules(self.folder_version_rules)
        self.privacy = _to_bool(self.privacy, False)
        # 等价路径（绝对/相对）冲突校验：同一文件夹不允许配置互相冲突的版本
        entries = [(r["folder"], r["version"]) for r in self.folder_version_rules]
        match_key_cache: dict[int, set[str]] = {}
        for i, (p1, v1) in enumerate(entries):
            k1 = match_key_cache.setdefault(
                i, folder_rule_match_keys(p1, self.source_root, self.temp_root)
            )
            for j in range(i + 1, len(entries)):
                p2, v2 = entries[j]
                if v1 == v2:
                    continue
                k2 = match_key_cache.setdefault(
                    j, folder_rule_match_keys(p2, self.source_root, self.temp_root)
                )
                if k1 & k2:
                    raise ConfigError(
                        f"同一文件夹存在冲突的版本规则：{p1}（{v1}）与 {p2}（{v2}）；请只保留一处"
                    )
        self.exclude_names = [str(x).strip() for x in (self.exclude_names or []) if str(x).strip()]
        self.threshold_bytes = _to_int(self.threshold_bytes, DEFAULT_THRESHOLD_BYTES)
        self.request_interval = max(0.1, _to_float(self.request_interval, DEFAULT_REQUEST_INTERVAL))
        self.workers = max(1, min(4, _to_int(self.workers, DEFAULT_WORKERS)))
        self.max_retries = max(1, _to_int(self.max_retries, 5))
        self.dir_settle_seconds = max(0.0, min(60.0, _to_float(self.dir_settle_seconds, DEFAULT_DIR_SETTLE_SECONDS)))
        if self.backend == "local":
            self.request_interval = 0.0
            self.dir_settle_seconds = 0.0
        hdb = str(self.history_db or "").strip()
        if hdb.lower() in ("off", "none", "false", "0"):
            hdb = ""
        elif hdb and hdb != ":memory:":
            hdb = str(Path(hdb).expanduser().resolve())
        self.history_db = hdb
        self.probe_specs = _to_bool(self.probe_specs, True)
        self.ffprobe_path = normalize_ffprobe_path(self.ffprobe_path)
        self.probe_timeout_seconds = max(
            3.0, min(60.0, _to_float(self.probe_timeout_seconds, DEFAULT_PROBE_TIMEOUT_SECONDS))
        )
        sc = str(self.spec_cache or "").strip()
        if sc.lower() in ("off", "none", "false", "0"):
            sc = ""
        elif sc:
            sc = str(Path(sc).expanduser().resolve())
        self.spec_cache = sc
        self.report_retention = max(0, _to_int(self.report_retention, DEFAULT_REPORT_RETENTION))
        # TgtoDrive 钩子字段：只做宽松规范化，不因配置缺失/非法导致 Config.load 失败（触发时再给出清晰提示）
        self.tgto_sync_enabled = _to_bool(self.tgto_sync_enabled, False)
        self.tgto_base_url = str(self.tgto_base_url or "").strip().rstrip("/")
        self.tgto_token = str(self.tgto_token or "")
        raw_group_id = self.tgto_group_id
        if isinstance(raw_group_id, bool):
            raw_group_id = ""
        elif isinstance(raw_group_id, float) and raw_group_id.is_integer():
            raw_group_id = int(raw_group_id)
        self.tgto_group_id = str(raw_group_id if raw_group_id is not None else "").strip()
        if self.runs_dir:
            self.runs_dir = str(Path(self.runs_dir).expanduser().resolve())

    def effective_folder_version_rules(self) -> list[dict]:
        """返回显式 folder_version_rules 的副本（按路径去重）。"""
        out: list[dict] = []
        seen: set[str] = set()
        for rule in self.folder_version_rules:
            key = rule["folder"].casefold()
            if key not in seen:
                seen.add(key)
                out.append(dict(rule))
        return out

    @property
    def ltx_root(self) -> str:
        return f"{self.dest_root}/{self.ltx_dir_name}"

    def category_root(self, category: str) -> str:
        return f"{self.dest_root}/{category}"

    @property
    def default_runs_dir(self) -> Path:
        if self.runs_dir:
            return Path(self.runs_dir)
        if self.backend == "local":
            return Path(DEFAULT_LOCAL_RUNS_DIR)
        return Path(__file__).resolve().parent.parent / "runs"

    def allowed_roots(self) -> list[str]:
        """路径白名单：仅用户明确指定的 source_root / dest_root / failed_root。"""
        roots = [self.source_root, self.dest_root]
        if self.failed_root:
            roots.append(self.failed_root)
        return roots

    def excluded_paths(self) -> set[str]:
        roots = set(self.allowed_roots())
        if self.temp_root and not self._legacy_same_root:
            roots.add(self.temp_root)
        return {f"{root}/{name}" for root in roots for name in self.exclude_names}

    def assert_under_temp(self, path: str) -> str:
        p = normalize_local_path(path) if self.backend == "local" else norm_path(path)
        pc = _local_cmp(p)
        if not any(pc == _local_cmp(root) or pc.startswith(_local_cmp(root) + "/") for root in self.allowed_roots()):
            raise ConfigError(f"拒绝访问配置目录（source_root/dest_root/failed_root）之外的路径：{path}")
        for ex in self.excluded_paths():
            exc = _local_cmp(ex)
            if pc == exc or pc.startswith(exc + "/"):
                raise ConfigError(f"拒绝访问排除目录：{path}")
        return p

    def is_excluded(self, path: str) -> bool:
        p = normalize_local_path(path) if self.backend == "local" else norm_path(path)
        pc = _local_cmp(p)
        return any(pc == _local_cmp(ex) or pc.startswith(_local_cmp(ex) + "/") for ex in self.excluded_paths())

    def to_public_dict(self) -> dict:
        return {
            "naming_model": NAMING_MODEL,
            "backend": self.backend,
            "base_url": self.base_url,
            "temp_root": self.temp_root,
            "source_root": self.source_root,
            "dest_root": self.dest_root,
            "failed_root": self.failed_root,
            "report_retention": self.report_retention,
            "ltx_root": self.ltx_root,
            "category_dirs": list(CATEGORY_DIRS),
            "folder_version_rules": self.effective_folder_version_rules(),
            "exclude_names": list(self.exclude_names),
            "threshold_bytes": self.threshold_bytes,
            "threshold_gib": round(self.threshold_bytes / 1024 ** 3, 3),
            "request_interval": self.request_interval,
            "workers": self.workers,
            "dir_settle_seconds": self.dir_settle_seconds,
            "history_db": self.history_db if self.history_db else "off",
            "probe_specs": self.probe_specs,
            "ffprobe_path": self.ffprobe_path,
            "probe_timeout_seconds": self.probe_timeout_seconds,
            "spec_cache": self.spec_cache if self.spec_cache else "off",
            "profile": self.profile,
        }

    @classmethod
    def load(cls, config_path: str | None = None, profile: str | None = None,
             *, use_env: bool = True) -> Config:
        def env_first(*names: str) -> str:
            if not use_env:
                return ""
            for n in names:
                v = os.environ.get(n)
                if v not in (None, ""):
                    return v
            return ""

        raw: dict = {}
        chosen = resolve_config_path(config_path)
        if chosen.exists():
            raw = read_config_document(chosen)
            config_document_version(raw)  # 校验版本；未来版本在此集中迁移
        elif config_path:
            raise ConfigError(f"配置文件不存在：{chosen}")
        prof = profile or env_first("MDX_PROFILE", "FH_PROFILE", "LTX_PROFILE")
        if prof:
            profiles = raw.get("profiles") or {}
            if not isinstance(profiles, dict) or prof not in profiles:
                raise ConfigError(f"配置文件中不存在 profile：{prof}")
            merged = {k: v for k, v in raw.items() if k != "profiles"}
            prof_data = profiles[prof]
            if not isinstance(prof_data, dict):
                raise ConfigError(f"profile 必须是对象：{prof}")
            if "token" in prof_data or "token_enc" in prof_data:
                # profile 显式声明了令牌字段时覆盖顶层继承的令牌字段
                merged.pop("token", None)
                merged.pop("token_enc", None)
            if "tgto_token" in prof_data or "tgto_token_enc" in prof_data:
                merged.pop("tgto_token", None)
                merged.pop("tgto_token_enc", None)
            merged.update(prof_data)
            raw = merged
        _reject_legacy_ltx_sources(raw)

        backend_value = str(raw.get("backend", "openlist") or "openlist").strip().lower()
        if backend_value not in ("openlist", "local"):
            raise ConfigError(f'非法的 backend：{backend_value!r}（只能是 "openlist" 或 "local"）')
        is_local = backend_value == "local"

        # 令牌解析优先级：OPENLIST_TOKEN（use_env=True 时）→ token_enc 解密 → 旧格式明文 token → 空
        # 本地直连模式不读取、不解密、不使用任何 OpenList 令牌。
        token_value = ""
        env_token = (os.environ.get("OPENLIST_TOKEN", "") if use_env else "") if not is_local else ""
        if not is_local and env_token:
            token_value = env_token
        elif not is_local:
            token_enc = raw.get("token_enc")
            plain_token = raw.get("token")
            if isinstance(token_enc, str) and token_enc:
                try:
                    token_value = unprotect_secret(token_enc)
                except SecretStoreError as exc:
                    raise ConfigError(str(exc)) from exc
            elif isinstance(plain_token, str) and plain_token:
                token_value = plain_token

        # TgtoDrive 钩子令牌解析优先级：TGTODRIVE_TOKEN（use_env=True 时）→ tgto_token_enc 解密
        # → 旧格式明文 tgto_token（仅兼容读取，下次保存自动升级）→ 空。
        # 钩子密文损坏不阻断整理主流程：按未配置处理，触发时给出明确警告。
        tgto_token_value = ""
        env_tgto_token = env_first("TGTODRIVE_TOKEN")
        if env_tgto_token:
            tgto_token_value = env_tgto_token
        else:
            tgto_enc = raw.get("tgto_token_enc")
            tgto_plain = raw.get("tgto_token")
            if isinstance(tgto_enc, str) and tgto_enc:
                try:
                    tgto_token_value = unprotect_secret(tgto_enc)
                except SecretStoreError:
                    tgto_token_value = ""
            elif isinstance(tgto_plain, str) and tgto_plain:
                tgto_token_value = tgto_plain

        def pick(*names, default=None):
            for n in names:
                if n in raw and raw[n] not in (None, ""):
                    return raw[n]
            return default

        def pick_path_or_off(*names, default=None):
            """可停用路径字段（history_db/spec_cache）专用解析，不改变其他字段的 pick 语义。

            - 键缺失或值为 None：使用默认路径 default；
            - 键存在且值为空串，或（去空白、大小写不敏感）off/none/false/0：显式停用，返回 ""；
            - 其他非空值：原样返回，由 Config.__post_init__ 做 expanduser/resolve。
            """
            for n in names:
                if n not in raw:
                    continue
                v = raw[n]
                if v is None:
                    continue
                text = str(v).strip()
                if text == "" or text.lower() in ("off", "none", "false", "0"):
                    return ""
                return v
            return default

        excl_raw = pick("exclude_names", default=None)
        if excl_raw is None:
            excl = list(DEFAULT_EXCLUDES)
        elif isinstance(excl_raw, str):
            excl = [x.strip() for x in excl_raw.split(",") if x.strip()]
        else:
            excl = [str(x) for x in excl_raw if str(x).strip()]

        rules_raw = env_first("MDX_FOLDER_VERSION_RULES") or pick("folder_version_rules", default=[])

        cfg = cls(
            base_url=("" if is_local else pick("base_url", "url", default=(os.environ.get("OPENLIST_URL", "") if use_env else "") or "http://127.0.0.1:5244")),
            token=token_value,
            backend=backend_value,
            temp_root=pick("temp_root", default=env_first("MDX_TEMP_ROOT", "FH_TEMP_ROOT", "LTX_TEMP_ROOT") or DEFAULT_TEMP_ROOT),
            source_root=pick("source_root", default=env_first("MDX_SOURCE_ROOT", "FH_SOURCE_ROOT", "LTX_SOURCE_ROOT")),
            dest_root=pick("dest_root", default=env_first("MDX_DEST_ROOT", "FH_DEST_ROOT", "LTX_DEST_ROOT")),
            failed_root=pick("failed_root", default=env_first("MDX_FAILED_ROOT", "FH_FAILED_ROOT", "LTX_FAILED_ROOT") or ""),
            ltx_dir_name=pick("ltx_dir_name", default=env_first("MDX_DIR_NAME", "FH_DIR_NAME", "LTX_DIR_NAME") or DEFAULT_LTX_DIR_NAME),
            folder_version_rules=parse_folder_version_rules(rules_raw),
            privacy=_to_bool(env_first("MDX_PRIVACY") or pick("privacy", default=False), False),
            exclude_names=excl,
            threshold_bytes=_to_int(env_first("MDX_THRESHOLD_BYTES", "FH_THRESHOLD_BYTES", "LTX_THRESHOLD_BYTES") or pick("threshold_bytes", default=DEFAULT_THRESHOLD_BYTES), DEFAULT_THRESHOLD_BYTES),
            request_interval=_to_float(env_first("MDX_REQUEST_INTERVAL", "FH_REQUEST_INTERVAL", "LTX_REQUEST_INTERVAL") or pick("request_interval", default=DEFAULT_REQUEST_INTERVAL), DEFAULT_REQUEST_INTERVAL),
            workers=_to_int(env_first("MDX_WORKERS", "FH_WORKERS", "LTX_WORKERS") or pick("workers", default=DEFAULT_WORKERS), DEFAULT_WORKERS),
            max_retries=pick("max_retries", default=5),
            runs_dir=pick("runs_dir", default=(DEFAULT_LOCAL_RUNS_DIR if is_local else "")),
            dir_settle_seconds=_to_float(env_first("MDX_DIR_SETTLE_SECONDS", "FH_DIR_SETTLE_SECONDS") or pick("dir_settle_seconds", default=DEFAULT_DIR_SETTLE_SECONDS), DEFAULT_DIR_SETTLE_SECONDS),
            history_db=(env_first("MDX_HISTORY_DB", "FH_HISTORY_DB") if not is_local else "") or pick_path_or_off(
                "history_db", default=(DEFAULT_LOCAL_HISTORY_DB if is_local else DEFAULT_HISTORY_DB)
            ),
            probe_specs=_to_bool(env_first("MDX_PROBE_SPECS", "FH_PROBE_SPECS") or pick("probe_specs", default=True), True),
            ffprobe_path=env_first("MDX_FFPROBE", "FFPROBE_PATH") or pick(
                "ffprobe_path",
                default=FFPROBE_AUTO
            ),
            probe_timeout_seconds=_to_float(env_first("MDX_PROBE_TIMEOUT", "FH_PROBE_TIMEOUT") or pick(
                "probe_timeout_seconds", default=DEFAULT_PROBE_TIMEOUT_SECONDS
            ), DEFAULT_PROBE_TIMEOUT_SECONDS),
            spec_cache=((env_first("MDX_SPEC_CACHE", "FH_SPEC_CACHE") if not is_local else "") or pick_path_or_off(
                "spec_cache", default=(DEFAULT_LOCAL_SPEC_CACHE if is_local else DEFAULT_SPEC_CACHE)
            )),
            report_retention=_to_int(
                env_first("MDX_REPORT_RETENTION") or pick("report_retention", default=DEFAULT_REPORT_RETENTION),
                DEFAULT_REPORT_RETENTION,
            ),
            tgto_sync_enabled=_to_bool(
                env_first("TGTODRIVE_STRM_SYNC") or pick("tgto_sync_enabled", default=False), False,
            ),
            tgto_base_url=env_first("TGTODRIVE_BASE_URL") or pick("tgto_base_url", default=""),
            tgto_token=tgto_token_value,
            tgto_group_id=env_first("TGTODRIVE_GROUP_ID") or pick("tgto_group_id", default=""),
            profile=prof,
        )
        # 环境变量显式覆盖（纯文档校验时跳过，避免环境变量掩盖刚保存文件的问题）
        # 本地模式忽略所有 OPENLIST_* 与云盘路径环境变量，防止网盘环境串入本地目录
        roots_overridden = False
        if use_env and not is_local:
            if os.environ.get("OPENLIST_URL"):
                cfg.base_url = os.environ["OPENLIST_URL"].rstrip("/")
            if os.environ.get("OPENLIST_TOKEN") is not None and os.environ.get("OPENLIST_TOKEN") != "":
                cfg.token = os.environ["OPENLIST_TOKEN"]
            if env_first("MDX_TEMP_ROOT", "FH_TEMP_ROOT", "LTX_TEMP_ROOT"):
                cfg.temp_root = norm_path(env_first("MDX_TEMP_ROOT", "FH_TEMP_ROOT", "LTX_TEMP_ROOT"))
                roots_overridden = True
            if env_first("MDX_SOURCE_ROOT", "FH_SOURCE_ROOT", "LTX_SOURCE_ROOT"):
                cfg.source_root = norm_path(env_first("MDX_SOURCE_ROOT", "FH_SOURCE_ROOT", "LTX_SOURCE_ROOT"))
                roots_overridden = True
            if env_first("MDX_DEST_ROOT", "FH_DEST_ROOT", "LTX_DEST_ROOT"):
                cfg.dest_root = norm_path(env_first("MDX_DEST_ROOT", "FH_DEST_ROOT", "LTX_DEST_ROOT"))
                roots_overridden = True
            if env_first("MDX_FAILED_ROOT", "FH_FAILED_ROOT", "LTX_FAILED_ROOT"):
                cfg.failed_root = norm_path(env_first("MDX_FAILED_ROOT", "FH_FAILED_ROOT", "LTX_FAILED_ROOT"))
                roots_overridden = True
            if env_first("MDX_DIR_NAME", "FH_DIR_NAME", "LTX_DIR_NAME"):
                cfg.ltx_dir_name = str(env_first("MDX_DIR_NAME", "FH_DIR_NAME", "LTX_DIR_NAME")).strip("/")
            if env_first("MDX_FOLDER_VERSION_RULES"):
                cfg.folder_version_rules = parse_folder_version_rules(env_first("MDX_FOLDER_VERSION_RULES"))
            if env_first("MDX_PRIVACY"):
                cfg.privacy = _to_bool(env_first("MDX_PRIVACY"), False)
            excl_env = env_first("MDX_EXCLUDES", "FH_EXCLUDES", "LTX_EXCLUDES")
            if excl_env:
                try:
                    val = json.loads(excl_env)
                    if isinstance(val, list):
                        cfg.exclude_names = [str(x) for x in val if str(x).strip()]
                except Exception:
                    cfg.exclude_names = [x.strip() for x in excl_env.split(",") if x.strip()]
        if roots_overridden:
            cfg._normalize_roots()
        if cfg.report_retention < 0:
            cfg.report_retention = DEFAULT_REPORT_RETENTION
        return cfg


def execution_config_projection(config) -> dict:
    """提取执行期必须与计划保持一致的配置字段。"""
    data = config.to_public_dict() if hasattr(config, "to_public_dict") else dict(config or {})
    return {key: data.get(key) for key in EXECUTION_CONFIG_KEYS}


def execution_config_mismatches(plan_config: dict, cfg: Config) -> list[str]:
    """返回计划配置与当前配置不一致的执行字段名列表。"""
    plan_proj = execution_config_projection(plan_config)
    cur_proj = execution_config_projection(cfg)
    return [key for key in EXECUTION_CONFIG_KEYS if plan_proj.get(key) != cur_proj.get(key)]