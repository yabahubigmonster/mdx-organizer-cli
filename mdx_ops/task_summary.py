"""任务总结报告：任何任务型子命令结束时统一输出【任务总结报告】并落盘 summary.json / summary.md。

设计要点：
- 进程内单例收集器（CLI 单线程顺序执行）；``main()`` 开始时调用 ``begin()`` 重置状态，
  结束时在 ``finally`` 中调用 ``finish()`` + ``emit()``。
- 终端块只打印到 stdout 末尾；``--json`` 模式不打印块（保持 stdout 为纯 JSON），但仍写摘要文件。
- 所有实现细节都吞掉自身异常，不得改变命令退出码或破坏已有输出。
- ``metrics`` 只允许数量/体积/状态等非敏感值，不得包含文件名、目录名、令牌、路径。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__
from .config import Config, read_config_document, resolve_config_path
from .privacy import display_path, scrub_obj, scrub_secrets

SCHEMA = "mdx-task-summary-v1"
BLOCK_HEADER = "==================== 任务总结报告 ===================="
BLOCK_FOOTER = "=" * 52
ERROR_LIMIT = 500

COMMAND_LABELS: dict[str, str] = {
    "organize": "一条龙整理",
    "plan": "只读计划（预览）",
    "apply": "执行计划",
    "repair": "已整理目录原地归一",
    "status": "查看运行进度",
    "doctor": "浅层只读体检",
    "audit": "只读巡检已整理目录",
    "prune-small": "已整理目录低体积视频清理",
    "find": "按番号定位已整理文件",
    "purge": "已整理目录定向删除",
    "history": "查看历史库",
    "history-import": "回填历史库",
    "history-rebuild": "重建历史库",
    "parse": "离线解析文件名",
    "privacy": "隐私模式开关",
    "folder-rule": "文件夹版本规则",
    "config-init": "首次配置",
    "config-set-dirs": "修改三个根目录",
    "config-threshold": "可选低阈值剔除设置",
    "config-tgto": "TgtoDrive 同步钩子配置",
    "tgto-groups": "查询 TgtoDrive 同步组",
}

STATUS_LABELS: dict[str, str] = {
    "success": "成功",
    "config_error": "配置错误",
    "interrupted": "已中断",
    "failed": "失败",
}

# 自带运行目录的命令：摘要写到 <run_dir>/summary.json|md；其余命令写到 <runs_dir>/_summaries/
_RUN_DIR_COMMANDS = frozenset({"plan", "apply", "organize", "repair", "purge"})

# 完整报告命令（A 类）：成功时也打印任务总结块并落盘 summary.json/md。
# 其余轻量命令（B 类：status/history/parse/privacy/folder-rule/config-*/tgto-groups）
# 成功时不打印块、不写摘要文件；任何命令只要未成功（退出码非 0 或状态非 success）
# 仍照常输出块并落盘，避免错误被静默。--json 模式始终不打印块（纯 JSON），
# selftest 由 cli 侧整体跳过。
FULL_REPORT_COMMANDS: frozenset[str] = frozenset({
    "organize",
    "plan",
    "apply",
    "repair",
    "doctor",
    "audit",
    "prune-small",
    "purge",
    "history-import",
    "history-rebuild",
})

# runs/_summaries 摘要文件保留上限（json + md 分别计数）；超出时按修改时间删除最旧的、
# 且仅限本工具生成的摘要命名（YYYYMMDD_HHMMSS_<命令>[_N].json|md），绝不触碰其他文件。
SUMMARY_KEEP_FILES = 100
_SUMMARY_FILE_RE = re.compile(r"^\d{8}_\d{6}_[0-9A-Za-z_.-]+(_\d+)?\.(json|md)$")

_state: dict[str, Any] = {}


def reset() -> None:
    """清空收集器状态。"""
    _state.clear()


def begin(command: str, *, config_path: str | None = None, profile: str | None = None) -> None:
    """开始一次任务总结记录。"""
    reset()
    _state.update({
        "command": str(command or "unknown"),
        "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "_t0": time.monotonic(),
        "metrics": {},
        "notes": [],
        "run_dir": None,
        "report_path": None,
        "log_path": None,
        "stage": "初始化",
        "error": None,
        "outcome": None,
        "config_path": config_path,
        "profile": profile,
    })


def _ensure() -> dict[str, Any]:
    if not _state:
        begin("unknown")
    return _state


def set_stage(stage: str) -> None:
    """更新失败时展示的阶段名。"""
    if stage:
        _ensure()["stage"] = str(stage)


def add(label: str, value: Any) -> None:
    """追加/覆盖一条指标（中文标签 → 单行字符串值；None 不添加）。"""
    if value is None:
        return
    name = str(label or "").strip()
    if not name:
        return
    text = str(value).replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip()
    _ensure()["metrics"][name] = text


def clear_metrics() -> None:
    """清空已记录的指标（供 organize 内部调用 plan/apply 后重写自己的最终指标）。"""
    _ensure()["metrics"] = {}


def _to_abs_path(path: Any) -> str | None:
    if path is None or str(path).strip() == "":
        return None
    p = Path(str(path)).expanduser()
    try:
        p = p.resolve()
    except Exception:
        pass
    return str(p)


def set_run_dir(path: Any) -> None:
    _ensure()["run_dir"] = _to_abs_path(path)


def set_report(path: Any) -> None:
    _ensure()["report_path"] = _to_abs_path(path)


def set_log(path: Any) -> None:
    _ensure()["log_path"] = _to_abs_path(path)


def note(text: str) -> None:
    s = str(text or "").strip()
    if s:
        _ensure()["notes"].append(s)


def set_error(text: str | None) -> None:
    if text is None or str(text).strip() == "":
        _ensure()["error"] = None
    else:
        _ensure()["error"] = str(text)


def set_outcome(outcome: str | None) -> None:
    """显式指定结果状态（如预览分支以退出码 2 提前返回，但并非配置错误）。"""
    if outcome in STATUS_LABELS:
        _ensure()["outcome"] = outcome


def _one_line(text: Any, limit: int = ERROR_LIMIT) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(s) > limit:
        s = s[: max(1, limit - 1)] + "…"
    return s


def finish(exit_code: int, outcome: str | None = None, error: str | None = None,
           stage: str | None = None) -> dict[str, Any]:
    """生成最终 summary dict。"""
    st = _ensure()
    now = datetime.now().astimezone()
    t0 = st.get("_t0")
    try:
        duration = round(max(0.0, time.monotonic() - float(t0 if t0 is not None else time.monotonic())), 1)
    except Exception:
        duration = 0.0
    code = int(exit_code)
    chosen = outcome if outcome in STATUS_LABELS else st.get("outcome")
    if chosen not in STATUS_LABELS:
        if code == 0:
            chosen = "success"
        elif code == 2:
            chosen = "config_error"
        elif code == 130:
            chosen = "interrupted"
        else:
            chosen = "failed"
    status = str(chosen)
    command = str(st.get("command") or "unknown")
    stage_text = str(stage).strip() if stage else str(st.get("stage") or "初始化")
    raw_err = error if error is not None else st.get("error")
    err_text = _one_line(raw_err) if raw_err not in (None, "") else None
    metrics = [{"label": k, "value": v} for k, v in (st.get("metrics") or {}).items()]
    return {
        "schema": SCHEMA,
        "command": command,
        "command_label": COMMAND_LABELS.get(command, command),
        "started_at": str(st.get("started_at") or now.isoformat(timespec="seconds")),
        "finished_at": now.isoformat(timespec="seconds"),
        "duration_seconds": duration,
        "exit_code": code,
        "status": status,
        "status_label": STATUS_LABELS[status],
        "failed_stage": None if status == "success" else stage_text,
        "error": err_text,
        "metrics": metrics,
        "run_dir": st.get("run_dir"),
        "report_path": st.get("report_path"),
        "log_path": st.get("log_path"),
        "notes": [str(n) for n in (st.get("notes") or []) if str(n).strip()],
        "summary_files": {"json": None, "md": None},
        "privacy": False,
        "tool_version": __version__,
    }


def _format_time(value: Any) -> str:
    text = str(value or "")
    try:
        return datetime.fromisoformat(text).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return text[:19].replace("T", " ")


def _display_field(path: Any, privacy: bool) -> str:
    if path is None or str(path).strip() == "":
        return "无"
    return display_path(path) if privacy else str(path)


def render_text(summary: dict[str, Any], *, privacy: bool = False) -> str:
    """渲染终端文本块（字段与行序固定）。"""
    command = str(summary.get("command") or "unknown")
    label = str(summary.get("command_label") or COMMAND_LABELS.get(command, command))
    status_label = str(summary.get("status_label") or STATUS_LABELS.get(str(summary.get("status")), "失败"))
    try:
        exit_code = int(summary.get("exit_code") or 0)
    except Exception:
        exit_code = 1
    try:
        duration = float(summary.get("duration_seconds") or 0.0)
    except Exception:
        duration = 0.0
    lines = [
        BLOCK_HEADER,
        f"任务：{command}（{label}）",
        f"时间：{_format_time(summary.get('started_at'))}，耗时 {duration:.1f} 秒",
        f"结果：{status_label}（退出码 {exit_code}）",
    ]
    if summary.get("failed_stage"):
        lines.append(f"失败阶段：{summary.get('failed_stage')}")
    if summary.get("error"):
        lines.append(f"错误：{summary.get('error')}")
    metrics = summary.get("metrics") or []
    if metrics:
        lines.append("指标：")
        for item in metrics:
            lines.append(f"  - {item.get('label')}：{item.get('value')}")
    else:
        lines.append("指标：无")
    lines.append(f"运行目录：{_display_field(summary.get('run_dir'), privacy)}")
    lines.append(f"报告：{_display_field(summary.get('report_path'), privacy)}")
    files = summary.get("summary_files") or {}
    md_path = files.get("md")
    if md_path:
        lines.append(f"摘要：{display_path(md_path) if privacy else str(md_path)}")
    else:
        lines.append("摘要：未生成")
    notes = [str(n).strip() for n in (summary.get("notes") or []) if str(n).strip()]
    lines.append(f"备注：{'；'.join(notes) if notes else '无'}")
    lines.append(BLOCK_FOOTER)
    return "\n".join(lines)


def render_markdown(summary: dict[str, Any]) -> str:
    """渲染 summary.md（可读版，字段与终端块一致，末尾附 tool_version）。"""
    command = str(summary.get("command") or "unknown")
    label = str(summary.get("command_label") or COMMAND_LABELS.get(command, command))
    status_label = str(summary.get("status_label") or STATUS_LABELS.get(str(summary.get("status")), "失败"))
    try:
        exit_code = int(summary.get("exit_code") or 0)
    except Exception:
        exit_code = 1
    try:
        duration = float(summary.get("duration_seconds") or 0.0)
    except Exception:
        duration = 0.0
    lines = [
        "# 任务总结报告",
        "",
        f"任务：{command}（{label}）",
        f"时间：{_format_time(summary.get('started_at'))}，耗时 {duration:.1f} 秒",
        f"结果：{status_label}（退出码 {exit_code}）",
    ]
    if summary.get("failed_stage"):
        lines.append(f"失败阶段：{summary.get('failed_stage')}")
    if summary.get("error"):
        lines.append(f"错误：{summary.get('error')}")
    metrics = summary.get("metrics") or []
    if metrics:
        lines.append("指标：")
        for item in metrics:
            lines.append(f"- {item.get('label')}：{item.get('value')}")
    else:
        lines.append("指标：无")
    lines.append(f"运行目录：{summary.get('run_dir') or '无'}")
    lines.append(f"报告：{summary.get('report_path') or '无'}")
    files = summary.get("summary_files") or {}
    lines.append(f"摘要：{files.get('md') or '未生成'}")
    notes = [str(n).strip() for n in (summary.get("notes") or []) if str(n).strip()]
    lines.append(f"备注：{'；'.join(notes) if notes else '无'}")
    lines.append(f"工具版本：{summary.get('tool_version') or __version__}")
    return "\n".join(lines) + "\n"


def _unique_summary_path(directory: Path, stem: str, ext: str = ".json") -> Path:
    """同一秒内重名摘要文件追加 _1、_2…（同时避开同名 json/md 对）。"""
    idx = 0
    while True:
        name = f"{stem}{ext}" if idx == 0 else f"{stem}_{idx}{ext}"
        candidate = Path(directory) / name
        sibling_ext = ".md" if ext == ".json" else ".json"
        sibling = candidate.with_suffix(sibling_ext)
        if not candidate.exists() and not sibling.exists():
            return candidate
        idx += 1


def _resolve_runs_dir() -> str | None:
    """解析摘要落盘用的 runs 目录。

    - 配置有效：优先显式 ``runs_dir``；未显式配置时用工具默认 runs 目录（``Config.default_runs_dir``）。
      自测隔离环境（``MDX_SELFTEST_ACTIVE=1``）不回落到工具默认目录，避免自测污染真实 runs/。
    - 配置加载失败：仅当原始配置文档显式提供 ``runs_dir`` 时使用，否则返回 None（不写摘要文件）。
    """
    config_path = _state.get("config_path")
    profile = _state.get("profile")
    try:
        cfg = Config.load(config_path, profile=profile)
    except Exception:
        cfg = None
    if cfg is not None:
        rd = str(getattr(cfg, "runs_dir", "") or "").strip()
        if rd:
            try:
                return str(Path(rd).expanduser().resolve())
            except Exception:
                return None
        if os.environ.get("MDX_SELFTEST_ACTIVE") == "1":
            return None
        try:
            return str(Path(cfg.default_runs_dir).expanduser().resolve())
        except Exception:
            return None
    try:
        path = resolve_config_path(config_path)
        raw = read_config_document(path)
    except Exception:
        return None
    candidates: list[Any] = []
    if profile:
        profiles = raw.get("profiles")
        if isinstance(profiles, dict) and isinstance(profiles.get(profile), dict):
            candidates.append(profiles[profile].get("runs_dir"))
    candidates.append(raw.get("runs_dir"))
    for val in candidates:
        if val not in (None, "") and str(val).strip():
            try:
                return str(Path(str(val).strip()).expanduser().resolve())
            except Exception:
                continue
    return None


def _resolve_summary_targets(summary: dict[str, Any]) -> tuple[Path, Path] | None:
    command = str(summary.get("command") or "unknown")
    run_dir = summary.get("run_dir")
    if command in _RUN_DIR_COMMANDS and run_dir:
        try:
            base = Path(str(run_dir)).expanduser()
            return base / "summary.json", base / "summary.md"
        except Exception:
            pass
    runs_dir = _resolve_runs_dir()
    if not runs_dir:
        return None
    safe_cmd = re.sub(r"[^0-9A-Za-z_.-]+", "_", command).strip("_") or "unknown"
    stem = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{safe_cmd}"
    directory = Path(runs_dir) / "_summaries"
    json_path = _unique_summary_path(directory, stem, ".json")
    return json_path, json_path.with_suffix(".md")


def should_report(summary: dict[str, Any]) -> bool:
    """是否输出完整总结（块 + 摘要文件）。

    A 类完整报告命令（``FULL_REPORT_COMMANDS``）总是输出；B 类轻量命令仅在未成功时输出
    （退出码非 0 或状态非 success），成功时静默。
    """
    command = str(summary.get("command") or "")
    if command in FULL_REPORT_COMMANDS:
        return True
    try:
        code = int(summary.get("exit_code") or 0)
    except Exception:
        code = 1
    return code != 0 or str(summary.get("status") or "") != "success"


def _prune_summaries(directory: Path, keep_files: int = SUMMARY_KEEP_FILES) -> None:
    """清理 ``runs/_summaries`` 中过旧的摘要文件（仅匹配本工具命名，失败静默）。

    保留最近 ``keep_files`` 个文件（json 与 md 各自计数）；按 mtime 从旧到新删除超出部分。
    """
    try:
        limit = int(keep_files)
        if limit <= 0:
            return
        names = [n for n in os.listdir(directory) if _SUMMARY_FILE_RE.match(n)]
        if len(names) <= limit:
            return
        entries: list[tuple[float, str, Path]] = []
        for name in names:
            path = Path(directory) / name
            try:
                entries.append((path.stat().st_mtime, name, path))
            except OSError:
                continue
        entries.sort(key=lambda item: (item[0], item[1]))
        for _, _, path in entries[: len(entries) - limit]:
            try:
                path.unlink()
            except OSError:
                pass
    except Exception:
        pass


def emit(summary: dict[str, Any], *, privacy: bool, secrets: list[str] | None = None,
         json_mode: bool = False) -> None:
    """写摘要文件并在非 --json 模式打印终端块；吞掉自身所有异常。

    轻量命令（B 类）成功时直接返回，不打印块也不写摘要文件；未成功时照常输出。
    """
    try:
        if not should_report(summary):
            summary["summary_files"] = {"json": None, "md": None}
            return
        summary["privacy"] = bool(privacy)
        json_path: Path | None = None
        md_path: Path | None = None
        written_json = False
        written_md = False
        try:
            targets = _resolve_summary_targets(summary)
            if targets is not None:
                json_path, md_path = targets
        except Exception:
            json_path = md_path = None
        if json_path is not None and md_path is not None:
            try:
                md_path.parent.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
            try:
                md_data = scrub_obj(
                    dict(summary, summary_files={"json": str(json_path), "md": str(md_path)}),
                    secrets=secrets,
                )
                md_path.write_text(render_markdown(md_data), encoding="utf-8")
                written_md = True
            except Exception:
                written_md = False
            files_meta = {
                "json": str(json_path),
                "md": str(md_path) if written_md else None,
            }
            try:
                json_data = scrub_obj(dict(summary, summary_files=files_meta), secrets=secrets)
                json_path.write_text(json.dumps(json_data, ensure_ascii=False, indent=2) + "\n",
                                     encoding="utf-8")
                written_json = True
            except Exception:
                written_json = False
            summary["summary_files"] = {
                "json": str(json_path) if written_json else None,
                "md": str(md_path) if written_md else None,
            }
            if json_path.parent.name == "_summaries":
                _prune_summaries(json_path.parent)
        else:
            summary["summary_files"] = {"json": None, "md": None}
        if not json_mode:
            text = scrub_secrets(render_text(summary, privacy=privacy), secrets=secrets)
            sys.stdout.write("\n" + text + "\n")
            try:
                sys.stdout.flush()
            except Exception:
                pass
    except Exception:
        pass