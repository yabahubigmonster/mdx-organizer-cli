"""history-rebuild 扫描快照：把限速只读扫描结果落盘，供 ``--from-rows`` 在本机直接复用。

快照包含真实云盘路径与文件名，只保存在本机（默认与历史库同目录），不上传云盘。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from .config import ConfigError, norm_path

SNAPSHOT_SCHEMA = "mdx-history-rebuild-scan/1"
MAX_SNAPSHOT_AGE_HOURS = 24
SNAPSHOT_FILE_NAME = "history_rebuild_scan.json"


def default_snapshot_path(cfg) -> Path:
    """默认快照路径：历史库文件同目录下的 history_rebuild_scan.json。"""
    return Path(cfg.history_db).expanduser().resolve().with_name(SNAPSHOT_FILE_NAME)


def _format_created_at(created_at) -> str:
    if created_at is None:
        return datetime.now(timezone.utc).astimezone().isoformat()
    if isinstance(created_at, datetime):
        dt = created_at
        if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    return str(created_at)


def _write_private_text(path: Path, text: str) -> None:
    """写入快照文本；POSIX 下从创建起即为 0600（失败不因 chmod 报错），Windows 不调用 chmod。"""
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


def write_scan_snapshot(path, dest_root, rows, summary, *, created_at=None) -> Path:
    """把扫描结果原子写入本地快照；父目录不存在则创建。"""
    target = Path(path).expanduser()
    summary = summary or {}
    try:
        videos_parsed = int(summary.get("videos_parsed", len(rows)))
    except (TypeError, ValueError):
        videos_parsed = len(rows)
    doc = {
        "schema": SNAPSHOT_SCHEMA,
        "created_at": _format_created_at(created_at),
        "dest_root": str(dest_root),
        "summary": {
            "folders_scanned": int(summary.get("folders_scanned") or 0),
            "videos_parsed": videos_parsed,
            "videos_unparsed": int(summary.get("videos_unparsed") or 0),
            "api_calls": int(summary.get("api_calls") or 0),
        },
        "rows": list(rows),
    }
    try:
        payload = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"扫描快照内容无法序列化为 JSON：{exc}") from exc
    parent = target.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConfigError(f"无法创建扫描快照目录：{parent}（{exc}）") from exc
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        _write_private_text(tmp, payload)
        os.replace(tmp, target)
    except OSError as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise ConfigError(f"写入扫描快照失败：{target}（{exc}）") from exc
    return target


def _parse_iso_with_tz(raw) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        return None
    return dt


def _is_nonempty_str(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _validate_row(idx: int, row, root: str) -> None:
    def fail(reason: str):
        raise ConfigError(f"扫描快照第 {idx} 行不合法：{reason}")

    if not isinstance(row, dict):
        fail("必须是对象")
    path = row.get("path")
    target_path = row.get("target_path")
    if not _is_nonempty_str(path):
        fail("path 缺失或为空")
    if not _is_nonempty_str(target_path):
        fail("target_path 缺失或为空")
    if path != target_path:
        fail("path 与 target_path 不一致")
    path_cmp = path.casefold() if os.name == "nt" else path
    root_cmp = root.casefold() if os.name == "nt" else root
    if not path_cmp.startswith(root_cmp + "/"):
        fail(f"path 不在当前已整理目录内（应以 {root}/ 开头）")
    for field in ("name", "number", "folder_rel"):
        if not _is_nonempty_str(row.get(field)):
            fail(f"{field} 缺失或为空")
    size = row.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        fail("size 必须是非负整数")
    if not isinstance(row.get("category"), str):
        fail("category 必须是字符串")


def load_scan_snapshot(path, dest_root, *, allow_stale=False, now=None) -> dict:
    """读取并校验扫描快照；任何不合法都抛 ConfigError（不抛裸异常）。"""
    target = Path(path).expanduser()
    if not target.exists():
        raise ConfigError(f"扫描快照不存在：{target}（请先运行 history-rebuild 预览生成快照）")
    if not target.is_file():
        raise ConfigError(f"扫描快照路径不是文件：{target}")
    try:
        raw_text = target.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"读取扫描快照失败：{target}（{exc}）") from exc
    try:
        doc = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ConfigError(f"扫描快照不是有效 JSON：{target}（{exc}）") from exc
    if not isinstance(doc, dict):
        raise ConfigError("扫描快照顶层必须是对象")
    schema = doc.get("schema")
    if schema != SNAPSHOT_SCHEMA:
        raise ConfigError(
            f"扫描快照版本不兼容（期望 {SNAPSHOT_SCHEMA}，实际 {schema!r}）；请重新运行 history-rebuild 扫描"
        )
    snap_dest = doc.get("dest_root")
    if not _is_nonempty_str(snap_dest):
        raise ConfigError("扫描快照缺少有效的 dest_root")
    try:
        root = norm_path(dest_root)
        snap_root = norm_path(str(snap_dest))
    except ConfigError as exc:
        raise ConfigError(f"扫描快照 dest_root 非法：{exc}") from exc
    if (snap_root.casefold() if os.name == "nt" else snap_root) != (
        root.casefold() if os.name == "nt" else root
    ):
        raise ConfigError(
            "扫描快照属于别的已整理目录（快照 dest_root 与当前配置不一致）；请重新扫描或换用对应快照"
        )
    created = _parse_iso_with_tz(doc.get("created_at"))
    if created is None:
        raise ConfigError("扫描快照 created_at 缺失或不是带时区的 ISO 时间")
    if now is None:
        now_dt = datetime.now(timezone.utc)
    elif isinstance(now, datetime):
        if now.tzinfo is None or now.tzinfo.utcoffset(now) is None:
            now_dt = now.replace(tzinfo=timezone.utc)
        else:
            now_dt = now
    else:
        parsed_now = _parse_iso_with_tz(now)
        if parsed_now is None:
            raise ConfigError("now 不是带时区的 ISO 时间")
        now_dt = parsed_now
    age = now_dt - created
    if age.total_seconds() > MAX_SNAPSHOT_AGE_HOURS * 3600 and not allow_stale:
        raise ConfigError(
            f"扫描快照已过期（超过 {MAX_SNAPSHOT_AGE_HOURS} 小时）：请重新运行 history-rebuild 扫描，或显式加 --allow-stale 复用旧快照"
        )
    rows = doc.get("rows")
    if not isinstance(rows, list):
        raise ConfigError("扫描快照 rows 必须是列表")
    for idx, row in enumerate(rows, 1):
        _validate_row(idx, row, root)
    if "summary" in doc:
        summary = doc.get("summary")
        if not isinstance(summary, dict):
            raise ConfigError("扫描快照 summary 必须是对象")
        if "videos_parsed" in summary:
            vp = summary.get("videos_parsed")
            if isinstance(vp, bool) or not isinstance(vp, int) or vp != len(rows):
                raise ConfigError(
                    f"扫描快照 summary.videos_parsed={vp!r} 与 rows 条数 {len(rows)} 不一致"
                )
    return doc