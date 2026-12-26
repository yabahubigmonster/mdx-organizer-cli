"""ffprobe 解析与可用性校验：显式配置优先，auto 系统优先/内置兜底。

设计约束（docs/整理流程规范.md 第 9 节）：
- 显式配置的路径/命令名优先级最高；不可用时直接报错，绝不静默回退。
- auto：优先系统 PATH 中可调用、校验通过的 ffprobe，失败后回退内置 tools/ffprobe/。
- 候选不能只靠 which：要检查文件/可执行权限，短超时执行 -version 与 -protocols，
  且 -protocols 必须支持 http（本地 Range 代理仅使用 http://127.0.0.1）。
- 本模块只负责“选用哪个 ffprobe”；实际探测仍必须经过 probe.py 的本地 Range 代理。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import FFPROBE_AUTO, bundled_ffprobe_path, normalize_ffprobe_path

DEFAULT_VALIDATION_TIMEOUT = 5.0
SOURCE_EXPLICIT = "explicit"
SOURCE_SYSTEM = "system"
SOURCE_BUNDLED = "bundled"
_SOURCE_LABELS = {
    SOURCE_EXPLICIT: "显式配置",
    SOURCE_SYSTEM: "系统 PATH",
    SOURCE_BUNDLED: "内置兜底",
}


@dataclass(frozen=True)
class FfprobeAttempt:
    source: str
    path: str
    ok: bool
    reason: str = ""
    version: str = ""

    @property
    def label(self) -> str:
        return f"{_SOURCE_LABELS.get(self.source, self.source)} {self.path}".strip()

    def summary(self) -> str:
        if self.ok:
            return f"{self.label}（可用；{self.version or '版本未知'}）"
        return f"{self.label}（{self.reason or '不可用'}）"


@dataclass(frozen=True)
class FfprobeResolution:
    requested: str
    path: str = ""
    source: str = ""
    version: str = ""
    attempts: tuple[FfprobeAttempt, ...] = ()
    error_kind: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.path)

    @property
    def source_label(self) -> str:
        return _SOURCE_LABELS.get(self.source, self.source)

    def detail(self) -> str:
        """非隐私模式 doctor / 日志用的完整说明（含实际路径与候选失败原因）。"""
        if not self.ok:
            return self.error_message()
        base = f"可用：{self.path}（{self.source_label}；{self.version or '版本未知'}）"
        if self.source == SOURCE_BUNDLED:
            failed = [a for a in self.attempts if a.source != SOURCE_BUNDLED and not a.ok]
            if failed:
                base += "；系统候选未采用：" + "；".join(a.summary() for a in failed)
        return base

    def privacy_detail(self) -> str:
        """隐私模式 doctor 说明：不暴露本地路径或候选路径。"""
        if not self.ok:
            return "未找到可用 ffprobe 或配置无效"
        return f"可用（{self.source_label}；{self.version or '版本未知'}）"

    def error_message(self) -> str:
        if self.error_kind == "empty":
            return "已启用规格探测但未配置 ffprobe_path；请配置 ffprobe 路径，或设 probe_specs=false / 使用 --no-probe"
        if self.error_kind == "explicit":
            attempts = "；".join(a.summary() for a in self.attempts) or "未提供候选"
            return (
                f"配置的 ffprobe 不可用：{attempts}；显式配置不会回退其他版本"
                "（请修正 ffprobe_path，或改为 auto，或设 probe_specs=false / 使用 --no-probe）"
            )
        attempts = "；".join(a.summary() for a in self.attempts) or "无候选"
        return (
            f"系统与内置 ffprobe 均不可用：{attempts}；"
            "请安装系统 ffprobe，或确认内置 tools/ffprobe/ 下的 ffprobe 已随包放置且可执行，"
            "或配置 ffprobe_path，或设 probe_specs=false / 使用 --no-probe"
        )


def _short_version_line(text: str) -> str:
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = re.search(r"ffprobe\s+version\s+(\S+)", line, re.I)
        if m:
            return f"ffprobe {m.group(1)}"
        if "copyright" in line.lower():
            return line.split("Copyright", 1)[0].strip()[:100]
        return line[:100]
    return ""


def _default_runner(cmd: list[str], timeout: float) -> Any:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=creationflags,
        check=False,
    )


def _parse_protocols(text: str) -> set[str]:
    found: set[str] = set()
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        token = stripped.split()[0].lower()
        if token and not token.endswith(":"):
            found.add(token)
    return found


def validate_ffprobe_candidate(
    path: str,
    *,
    timeout: float = DEFAULT_VALIDATION_TIMEOUT,
    runner: Callable[[list[str], float], Any] | None = None,
) -> tuple[bool, str, str]:
    """校验单个 ffprobe 可执行文件，返回 (是否可用, 失败原因, 短版本串)。"""
    raw = str(path or "").strip()
    if not raw:
        return False, "路径为空", ""
    p = Path(raw).expanduser()
    if not p.exists():
        return False, "路径不存在", ""
    if not p.is_file():
        return False, "不是普通文件", ""
    if os.name == "posix" and not os.access(str(p), os.X_OK):
        return False, "缺少可执行权限", ""

    run = runner or _default_runner
    try:
        version_proc = run([raw, "-version"], timeout)
    except subprocess.TimeoutExpired:
        return False, "ffprobe -version 超时", ""
    except OSError as exc:
        return False, f"无法启动进程：{type(exc).__name__}", ""
    except Exception as exc:
        return False, f"版本校验异常：{type(exc).__name__}", ""
    version_out = f"{getattr(version_proc, 'stdout', '') or ''}\n{getattr(version_proc, 'stderr', '') or ''}"
    if int(getattr(version_proc, "returncode", -1)) != 0:
        return False, f"ffprobe -version 退出码 {getattr(version_proc, 'returncode', 'unknown')}", ""
    if "ffprobe" not in version_out.lower():
        return False, "不是 ffprobe（-version 输出未包含 ffprobe）", ""
    version = _short_version_line(version_out)

    try:
        protocols_proc = run([raw, "-protocols"], timeout)
    except subprocess.TimeoutExpired:
        return False, "ffprobe -protocols 超时", ""
    except OSError as exc:
        return False, f"无法启动进程：{type(exc).__name__}", ""
    except Exception as exc:
        return False, f"协议校验异常：{type(exc).__name__}", ""
    protocols_out = f"{getattr(protocols_proc, 'stdout', '') or ''}\n{getattr(protocols_proc, 'stderr', '') or ''}"
    if int(getattr(protocols_proc, "returncode", -1)) != 0:
        return False, f"ffprobe -protocols 退出码 {getattr(protocols_proc, 'returncode', 'unknown')}", ""
    if "http" not in _parse_protocols(protocols_out):
        return False, "不支持 http 协议（无法配合本地 Range 代理）", ""
    return True, "", version


def _has_path_separator(text: str) -> bool:
    separators = {"/", os.sep}
    if os.altsep:
        separators.add(os.altsep)
    return any(sep in text for sep in separators)


def resolve_ffprobe(
    value: Any,
    *,
    project_root: str | Path | None = None,
    which: Callable[[str], str | None] | None = None,
    validator: Callable[[str], tuple[bool, str, str]] | None = None,
    bundled_path: str | Path | None = None,
    timeout: float = DEFAULT_VALIDATION_TIMEOUT,
) -> FfprobeResolution:
    """按“显式 > 系统 PATH > 内置兜底”解析可用 ffprobe；失败返回带候选记录的结果。"""
    requested = normalize_ffprobe_path(value)
    if not requested:
        return FfprobeResolution(requested=requested, error_kind="empty")

    which_fn = which or shutil.which
    root = Path(project_root).resolve() if project_root else Path(__file__).resolve().parent.parent

    def validate(candidate: str) -> tuple[bool, str, str]:
        if validator is not None:
            return validator(candidate)
        return validate_ffprobe_candidate(candidate, timeout=timeout)

    if requested == FFPROBE_AUTO:
        attempts: list[FfprobeAttempt] = []
        system_found = which_fn("ffprobe") or ""
        if system_found:
            ok, reason, version = validate(system_found)
            attempts.append(FfprobeAttempt(SOURCE_SYSTEM, system_found, ok, reason, version))
            if ok:
                return FfprobeResolution(
                    requested=requested, path=system_found, source=SOURCE_SYSTEM,
                    version=version, attempts=tuple(attempts),
                )
        else:
            attempts.append(FfprobeAttempt(SOURCE_SYSTEM, "ffprobe", False, "PATH 中未找到 ffprobe"))

        bundled = Path(bundled_path) if bundled_path is not None else bundled_ffprobe_path()
        bundled_text = str(bundled)
        ok, reason, version = validate(bundled_text)
        attempts.append(FfprobeAttempt(SOURCE_BUNDLED, bundled_text, ok, reason, version))
        if ok:
            return FfprobeResolution(
                requested=requested, path=bundled_text, source=SOURCE_BUNDLED,
                version=version, attempts=tuple(attempts),
            )
        return FfprobeResolution(
            requested=requested, attempts=tuple(attempts), error_kind="auto",
        )

    # 显式配置：绝对路径 / 相对项目根路径 / PATH 命令名；失败不回退。
    p = Path(requested).expanduser()
    if p.is_absolute() or _has_path_separator(requested):
        candidate = str(p if p.is_absolute() else (root / p))
        if not candidate:
            return FfprobeResolution(
                requested=requested,
                attempts=(FfprobeAttempt(SOURCE_EXPLICIT, requested, False, "路径为空"),),
                error_kind="explicit",
            )
    else:
        candidate = which_fn(requested) or ""
        if not candidate:
            return FfprobeResolution(
                requested=requested,
                attempts=(FfprobeAttempt(SOURCE_EXPLICIT, requested, False, "PATH 中未找到该命令"),),
                error_kind="explicit",
            )
    ok, reason, version = validate(candidate)
    attempt = FfprobeAttempt(SOURCE_EXPLICIT, candidate, ok, reason, version)
    if ok:
        return FfprobeResolution(
            requested=requested, path=candidate, source=SOURCE_EXPLICIT,
            version=version, attempts=(attempt,),
        )
    return FfprobeResolution(
        requested=requested, attempts=(attempt,), error_kind="explicit",
    )