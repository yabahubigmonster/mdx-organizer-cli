"""隐私模式：输出脱敏、错误分类、运行报告生成与开关继承。

隐私模式只影响对话/终端输出与执行器日志，不改变云盘操作。
本地运行目录的 plan.json / plan.csv / actions.jsonl / report.md 等仍保留完整敏感明细，不受隐私模式影响。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

_TRUE_VALUES = {"1", "true", "yes", "on", "y", "是"}

_SECRET_KEY = r"(?:token|authorization|password|passwd|pwd|secret|cookie|access[_-]?token|refresh[_-]?token|api[_-]?key)"
_TOKEN_RE = re.compile(
    r"(?i)\b(?P<key>" + _SECRET_KEY + r")\b[\"']?\s*[=:]\s*"
    r"(?P<val>\"[^\"]*\"|'[^']*'|[^\s,;\"'}\]]+)"
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(authorization)\b[\"']?\s*[=:]\s*(?:(?:bearer|basic|token)\s+)?[^\s,;\"'}\)]+"
)
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}")
_URL_RE = re.compile(r"https?://[^\s\]\)\"']+")
_CODE_RE = re.compile(r"(?:\[(\d{3})\b|HTTP\s+(\d{3})\b|code\s*[=:]\s*(\w+))", re.I)


def _env_truthy(value) -> bool:
    return str(value or "").strip().lower() in _TRUE_VALUES


def is_env_enabled() -> bool:
    return _env_truthy(os.environ.get("MDX_PRIVACY"))


def resolve_privacy(flag: bool = False, cfg=None, run_privacy=None) -> bool:
    """隐私开关合并：单次 --privacy / 环境变量 / 计划运行快照 / 持久配置，任一为真即开启。"""
    return bool(flag) or is_env_enabled() or bool(run_privacy) or bool(getattr(cfg, "privacy", False))


def scrub_secrets(text, secrets=None) -> str:
    """常规模式也清理令牌、Authorization 与 URL，避免异常/提示回显敏感凭据。

    secrets 可传入已知令牌原文（例如配置/环境变量里的 token），即使没有 key=value
    上下文也会替换为 ***；过短（<4 字符）的值跳过，避免破坏正常文本。
    """
    s = str(text or "")
    for sec in secrets or ():
        sec = str(sec or "")
        if len(sec) >= 4 and sec in s:
            s = s.replace(sec, "***")
    s = _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)}=***", s)
    s = _TOKEN_RE.sub(lambda m: f"{m.group('key')}=***", s)
    s = _BEARER_RE.sub(lambda m: f"{m.group(1)}=***", s)
    s = _URL_RE.sub("[URL已隐藏]", s)
    return s


def redact_url_credentials(url) -> str:
    """仅隐藏 URL 中的 userinfo 与敏感查询参数值，保留正常主机/路径用于诊断展示。"""
    s = str(url or "")
    try:
        parts = urlsplit(s)
        if parts.username is not None or parts.password is not None:
            host = parts.hostname or ""
            if parts.port:
                host = f"{host}:{parts.port}"
            s = urlunsplit((parts.scheme, f"***@{host}", parts.path, parts.query, parts.fragment))
    except Exception:
        pass
    return _TOKEN_RE.sub(lambda m: f"{m.group('key')}=***", s)


def scrub_obj(obj, secrets=None):
    """递归清理结构中的字符串（用于 JSON/摘要输出），不改变键名与结构。"""
    if isinstance(obj, str):
        return scrub_secrets(obj, secrets=secrets)
    if isinstance(obj, list):
        return [scrub_obj(x, secrets=secrets) for x in obj]
    if isinstance(obj, tuple):
        return [scrub_obj(x, secrets=secrets) for x in obj]
    if isinstance(obj, dict):
        return {k: scrub_obj(v, secrets=secrets) for k, v in obj.items()}
    return obj


def safe_error(exc_or_msg) -> str:
    """隐私模式错误摘要：固定分类 + 错误码，不暴露路径/文件名/异常原文。"""
    msg = str(exc_or_msg or "")
    if "详情已隐藏" in msg:
        return scrub_secrets(msg)[:300]
    low = msg.lower()
    m = _CODE_RE.search(msg)
    code = ""
    if m:
        code = m.group(1) or m.group(2) or m.group(3) or ""
    if code and code.isdigit() and code == "429":
        cat = "触发限流"
    elif any(k in low for k in ("timeout", "timed out", "超时")):
        cat = "网络超时"
    elif any(k in low for k in ("401", "403", "unauthorized", "forbidden", "鉴权", "未授权", "无权限")):
        cat = "鉴权失败"
    elif code == "429" or any(k in low for k in ("rate limit", "too many requests", "限流", "频繁")):
        cat = "触发限流"
    elif any(k in low for k in ("not found", "not exist", "no such", "object not found", "不存在")) or code == "404":
        cat = "目标不存在"
    elif any(k in low for k in ("不一致", "mismatch", "expected=", "actual=", "校验失败")):
        cat = "数据校验不一致"
    elif code in {"500", "502", "503", "504"} or any(k in low for k in ("server error", "bad gateway", "服务端")):
        cat = "服务端错误"
    elif any(k in low for k in ("network", "connection", "urlopen", "网络", "连接", "dns")):
        cat = "网络异常"
    elif any(k in low for k in ("取消", "中断", "cancel", "interrupt")):
        cat = "任务中断"
    else:
        cat = "处理出错"
    suffix = f"（代码 {code}，详情已隐藏）" if code else "（详情已隐藏）"
    return f"{cat}{suffix}"


def display_path(path) -> str:
    """输出用本地路径：仅当位于当前目录内时返回相对路径，否则只返回文件名，避免回显主目录/父目录名。"""
    p = Path(path)
    try:
        rel = os.path.relpath(str(p), str(Path.cwd()))
        if not rel.startswith("..") and not os.path.isabs(rel):
            return rel
    except Exception:
        pass
    return p.name


def plan_summary_public(summary: dict) -> dict:
    """计划摘要脱敏视图：保持字段结构与类型，占位隐藏路径与目标目录名。"""
    out = dict(summary or {})
    if "failed_root" in out:
        out["failed_root"] = "已隐藏"
    for key in ("existing_collision_folders", "existing_empty_folders_used"):
        if key in out:
            items = out.get(key) or []
            out[key] = [f"#{i}" for i, _ in enumerate(items, 1)]
    return out


def _redact_fail_map(mp):
    """失败映射脱敏并保持 dict 结构：原键为路径，替换为 #序号。"""
    if not mp:
        return mp
    if isinstance(mp, dict):
        return {f"#{i}": safe_error(v) for i, v in enumerate(mp.values(), 1)}
    if isinstance(mp, list):
        out = {}
        for i, v in enumerate(mp, 1):
            if isinstance(v, dict):
                out[f"#{i}"] = safe_error(v.get("error") or v.get("reason") or "")
            else:
                out[f"#{i}"] = safe_error(v)
        return out
    return {"#1": safe_error(mp)}


def status_public(out: dict) -> dict:
    """status 输出脱敏：隐藏本地绝对路径、失败项路径与历史库失败路径；保持字段结构。"""
    res: dict[str, Any] = {
        "run_dir": display_path(out.get("run_dir") or ""),
        "progress_file": Path(str(out.get("progress_file") or "")).name,
        "summary_file": Path(str(out.get("summary_file") or "")).name,
        "progress": None,
        "summary": None,
    }
    pr = out.get("progress")
    if pr:
        res["progress"] = {
            "updated_at": pr.get("updated_at"),
            "counts": pr.get("counts"),
            "move_retries": pr.get("move_retries"),
            "trash_failed": _redact_fail_map(pr.get("trash_failed")),
            "move_failed": _redact_fail_map(pr.get("move_failed")),
            "failed_failed": _redact_fail_map(pr.get("failed_failed")),
        }
    s = out.get("summary")
    if s:
        sm = dict(s)
        if "failed_root" in sm:
            sm["failed_root"] = "已隐藏"
        sm["errors"] = [safe_error(e) for e in (s.get("errors") or [])]
        hfail = sm.get("history_record_failed")
        if isinstance(hfail, dict) and hfail:
            sm["history_record_failed"] = {
                f"#{i}": safe_error(v) for i, v in enumerate(hfail.values(), 1)
            }
        elif hfail:
            sm["history_record_failed"] = {"#1": safe_error(hfail)}
        sm["trash_numbered_videos"] = [
            {"number": it.get("number"), "size_GiB": it.get("size_GiB"),
             "reason": it.get("reason"), "path": "已隐藏",
             "done": it.get("done", True)}
            for it in (s.get("trash_numbered_videos") or [])
        ]
        sm["failed_items"] = [
            {"path": "已隐藏", "name": "已隐藏", "size": it.get("size"),
             "reason": it.get("reason"), "target": "已隐藏",
             "done": it.get("done"), "verified": it.get("verified")}
            for it in (s.get("failed_items") or [])
        ]
        carried = sm.get("skip_files_carried_to_recycle")
        if isinstance(carried, dict):
            carried_out = dict(carried)
            carried_out["files"] = [
                {"name": "已隐藏", "size": it.get("size"), "path": "已隐藏"}
                for it in (carried.get("files") or []) if isinstance(it, dict)
            ]
            sm["skip_files_carried_to_recycle"] = carried_out
        res["summary"] = sm
    return res


def audit_public(a: dict) -> dict:
    res = dict(a or {})
    res.pop("ltx_root", None)
    res["root_files"] = {"count": len(res.get("root_files") or [])}
    if res.get("deep_result"):
        d = dict(res["deep_result"])
        d["empty_folders"] = {"count": len(d.get("empty_folders") or [])}
        d["problems"] = {"count": len(d.get("problems") or [])}
        res["deep_result"] = d
    res["below_threshold"] = [
        {"index": i, "GiB": it.get("GiB")}
        for i, it in enumerate(res.get("below_threshold") or [], 1)
    ]
    if isinstance(res.get("dup_size"), dict):
        ds = dict(res["dup_size"])
        groups_out = []
        for g in ds.get("groups") or []:
            go = {
                "size_bytes": g.get("size_bytes"),
                "numbers": list(g.get("numbers") or []),
            }
            if "rows" in g:
                go["rows"] = [
                    {"number": r.get("number"), "size_bytes": r.get("size_bytes")}
                    for r in (g.get("rows") or [])
                ]
            if "row_count" in g:
                go["row_count"] = g.get("row_count")
            groups_out.append(go)
        ds["groups"] = groups_out
        if "group_count" in ds:
            ds["group_count"] = len(groups_out)
        res["dup_size"] = ds
    return res


def prune_public(res: dict) -> dict:
    """prune-small 隐私视图：隐藏所有真实路径/文件名/历史库明细，保留数量、体积与原因。"""
    out = dict(res or {})
    root = str(out.get("dest_root") or "")
    out.pop("ltx_root", None)
    out.pop("dest_root", None)
    for key in ("empty_folders", "removed_folders"):
        out[key] = [f"#{i}" for i, _ in enumerate(out.get(key) or [], 1)]
    out["candidates"] = [
        {"index": i, "size_GiB": round(int(c.get("size") or 0) / 1024 ** 3, 3),
         "subtitle_count": int(c.get("subtitle_count") or 0),
         "subtitle_bytes": int(c.get("subtitle_bytes") or 0)}
        for i, c in enumerate(out.get("candidates") or [], 1)
    ]
    out["candidates_preview"] = [
        {"index": i, "size_GiB": round(int(c.get("size") or 0) / 1024 ** 3, 3),
         "subtitle_count": int(c.get("subtitle_count") or 0),
         "subtitle_bytes": int(c.get("subtitle_bytes") or 0)}
        for i, c in enumerate(out.get("candidates_preview") or [], 1)
    ]
    out["removed"] = [
        {"index": i, "size_GiB": round(int(it.get("size") or 0) / 1024 ** 3, 3),
         "subtitle_count": int(it.get("subtitle_count") or 0)}
        for i, it in enumerate(out.get("removed") or [], 1)
    ]
    out["removed_subtitles"] = [
        {"index": i, "size": int(it.get("size") or 0)}
        for i, it in enumerate(out.get("removed_subtitles") or [], 1)
    ]
    out["failed"] = [
        {"index": i, "kind": (f.get("kind") if isinstance(f, dict) else None),
         "error": safe_error(f.get("error") or "") if isinstance(f, dict) else safe_error(f)}
        for i, f in enumerate(out.get("failed") or [], 1)
    ]
    out["skipped"] = [
        {"index": i, "reason": (s.get("reason") if isinstance(s, dict) else "未知")}
        for i, s in enumerate(out.get("skipped") or [], 1)
    ]
    out["history_removed"] = [
        {"index": i, "identity_key": "已隐藏", "target_path": "已隐藏",
         "folder_rel": "已隐藏", "target_name": "已隐藏"}
        for i, _ in enumerate(out.get("history_removed") or [], 1)
    ]
    if out.get("history_backup"):
        out["history_backup"] = "已隐藏"
    out["errors"] = [
        (safe_error(e).replace(root, "已隐藏") if root else safe_error(e))
        for e in (out.get("errors") or [])
    ]
    return out


def find_public(res: dict[str, Any]) -> dict[str, Any]:
    """find 隐私视图：隐藏全部路径/目录名/文件名/历史目标明细，保留查询、计数、体积与状态。"""
    out: dict[str, Any] = {
        "generated_at": res.get("generated_at"),
        "number_query": res.get("number_query"),
        "number_keys": list(res.get("number_keys") or []),
        "history_enabled": bool(res.get("history_enabled")),
        "history_matches": [
            {
                "index": i,
                "size_bytes": row.get("size_bytes"),
                "part": row.get("part"),
                "version_tier": row.get("version_tier"),
                "cloud_status": row.get("cloud_status"),
            }
            for i, row in enumerate(res.get("history_matches") or [], 1)
        ],
        "scan_used": bool(res.get("scan_used")),
        "directories": [
            {
                "index": i,
                "in_history": bool(d.get("in_history")),
                "file_count": int(d.get("file_count") or 0),
                "total_bytes": int(d.get("total_bytes") or 0),
                "files": [
                    {
                        "index": j,
                        "size": int(f.get("size") or 0),
                        "kind": f.get("kind"),
                    }
                    for j, f in enumerate(d.get("files") or [], 1)
                ],
            }
            for i, d in enumerate(res.get("directories") or [], 1)
        ],
        "loose_files": [
            {
                "index": i,
                "size": int(f.get("size") or 0),
                "kind": f.get("kind"),
            }
            for i, f in enumerate(res.get("loose_files") or [], 1)
        ],
        "total_files": int(res.get("total_files") or 0),
        "total_bytes": int(res.get("total_bytes") or 0),
        "errors": [safe_error(e) for e in (res.get("errors") or [])],
    }
    return out


def purge_public(res: dict[str, Any]) -> dict[str, Any]:
    """purge 隐私视图：隐藏 dest_root、全部路径/名称/目录名/历史明细，保留统计与原因。"""
    out = dict(res or {})

    def _file_items(items: Any) -> list[dict[str, Any]]:
        return [
            {
                "index": i,
                "size": int(x.get("size") or 0),
                "kind": x.get("kind"),
            }
            for i, x in enumerate(items or [], 1)
            if isinstance(x, dict)
        ]

    out.pop("dest_root", None)
    out.pop("path_rel", None)
    out["targets"] = _file_items(out.get("targets"))
    out["removed"] = _file_items(out.get("removed"))
    out["already_absent"] = _file_items(out.get("already_absent"))
    out["target_dirs"] = [
        {"index": i} for i, _ in enumerate(out.get("target_dirs") or [], 1)
    ]
    out["removed_folders"] = [
        {"index": i} for i, _ in enumerate(out.get("removed_folders") or [], 1)
    ]
    out["skipped"] = [
        {
            "index": i,
            "kind": s.get("kind") if isinstance(s, dict) else None,
            "reason": s.get("reason") if isinstance(s, dict) else "未知",
        }
        for i, s in enumerate(out.get("skipped") or [], 1)
    ]
    out["failed"] = [
        {
            "index": i,
            "kind": f.get("kind") if isinstance(f, dict) else None,
            "error": safe_error(f.get("error") or "") if isinstance(f, dict) else safe_error(f),
        }
        for i, f in enumerate(out.get("failed") or [], 1)
    ]
    out["history_removed"] = [
        {"index": i} for i, _ in enumerate(out.get("history_removed") or [], 1)
    ]
    if out.get("history_backup"):
        out["history_backup"] = "已隐藏"
    if out.get("run_dir"):
        out["run_dir"] = "已隐藏"
    out["errors"] = [safe_error(e) for e in (out.get("errors") or [])]
    return out


def repair_plan_public(plan: dict) -> dict:
    out = dict(plan or {})
    if "dest_root" in out:
        out["dest_root"] = "已隐藏"
    out["holds"] = [
        {"index": i, "reason": h.get("reason")}
        for i, h in enumerate(out.get("holds") or [], 1)
    ]
    return out


def repair_summary_public(summary: dict) -> dict:
    out = dict(summary or {})
    if "dest_root" in out:
        out["dest_root"] = "已隐藏"
    if "backup_path" in out:
        out["backup_path"] = "已隐藏"
    errs = []
    for i, e in enumerate(out.get("errors") or [], 1):
        if isinstance(e, dict):
            errs.append({"index": i, "reason": e.get("reason"),
                         "error": safe_error(e.get("error") or "")})
        else:
            errs.append({"index": i, "error": safe_error(e)})
    out["errors"] = errs
    for key in ("verify_errors", "verify_mismatches"):
        if out.get(key):
            out[key] = [{"index": i, "error": safe_error(x)}
                        for i, x in enumerate(out.get(key) or [], 1)]
    return out


def history_public(records: list[dict], total: int) -> dict:
    out_records = []
    for r in records or []:
        spec_summary = "{}"
        spec = r.get("spec_json")
        if spec:
            try:
                parsed = json.loads(spec)
                if parsed.get("resolution"):
                    spec_summary = json.dumps({"resolution": parsed.get("resolution")},
                                              ensure_ascii=False)
            except Exception:
                pass
        out_records.append({
            "identity_key": "已隐藏",
            "number": r.get("number"),
            "extra": r.get("extra"),
            "part": r.get("part"),
            "version_tier": r.get("version_tier"),
            "mosaic": r.get("mosaic"),
            "subtitle": r.get("subtitle"),
            "size_bytes": r.get("size_bytes"),
            "resolution_height": r.get("resolution_height"),
            "category": r.get("category"),
            "target_path": "已隐藏",
            "folder_rel": "已隐藏",
            "target_name": "已隐藏",
            "source_path": "已隐藏",
            "source_name": "已隐藏",
            "spec_json": spec_summary,
            "first_organized_at": r.get("first_organized_at"),
            "updated_at": r.get("updated_at"),
        })
    return {"history_db": "已隐藏", "total": total, "records": out_records}


def _md_lines(items: list, fmt) -> str:
    if not items:
        return "- 无\n"
    return "".join(f"- {fmt(i, it)}\n" for i, it in enumerate(items, 1))


def build_plan_report(plan: dict) -> str:
    s = plan.get("summary") or {}
    cfg = plan.get("config") or {}
    lines = [
        "# MDx整理工具 计划报告",
        "",
        f"- 生成时间：{plan.get('generated_at')}",
        f"- 工具版本：{plan.get('tool_version')} / plan_version={plan.get('plan_version')}",
        f"- 待整理目录：{cfg.get('source_root')}",
        f"- 已整理目录：{cfg.get('dest_root')}",
        f"- 识别失败目录：{plan.get('failed_root')}",
        f"- 隐私模式生成：{bool(plan.get('privacy'))}",
        "",
        "## 汇总",
        "",
        f"- 文件总数：{s.get('total_files')}（{s.get('total_GiB')} GiB）",
        f"- 待归档：{s.get('archive_count')} 条，{s.get('archive_GiB')} GiB，分类={json.dumps(s.get('archive_category_counts') or {}, ensure_ascii=False)}",
        f"- 待回收：{s.get('trash_count')} 条，{s.get('trash_GiB')} GiB，原因={json.dumps(s.get('trash_reasons') or {}, ensure_ascii=False)}",
        f"- 广告小视频剔除（固定 50 MiB）：{s.get('ad_excluded_count', 0)} 条，{s.get('ad_excluded_bytes', 0)} B（{s.get('ad_excluded_GiB', 0)} GiB；原因 below_ad_threshold，固定启用不可关闭）",
        f"- 低于阈值剔除（可选阈值）：{s.get('below_threshold_count', 0)} 条，{s.get('below_threshold_bytes', 0)} B（{s.get('below_threshold_GiB', 0)} GiB；阈值 {plan.get('threshold_bytes', 0)} B，{'启用' if plan.get('threshold_enabled') else '关闭'}，来源 {plan.get('threshold_source') or ('config' if plan.get('threshold_enabled') else 'off')}）",
        f"- 识别失败：{s.get('failed_count', 0)} 条，原因={json.dumps(s.get('failed_reasons') or {}, ensure_ascii=False)}",
        f"- 更优替换旧档：{s.get('replacement_count', 0)} 条",
        f"- 人工复核：{s.get('hold_count')} 条；跳过：{s.get('skip_count')} 条",
        "",
        "## 待移入回收站的番号视频",
        "",
        _md_lines(plan.get("trash_numbered_videos") or [], lambda i, it: (
            f"#{i} | {it.get('number')} | {it.get('size_GiB')} GiB | 原因={it.get('reason')} | 原路径={it.get('path')}"
        )),
        "## 待被替换的旧档视频",
        "",
        _md_lines(plan.get("replaced_numbered_videos") or [], lambda i, it: (
            f"#{i} | {it.get('number')} | {it.get('size_GiB')} GiB | 原因={it.get('reason')} | "
            f"原路径={it.get('path')} | 新目标={it.get('new_target')}"
        )),
        "## 人工复核",
        "",
        "- 原因说明：`possible_duplicate_same_size` = 同字节跨番号疑似重复（大小严格大于 50 MiB 且历史库存在同字节但不同归一番号的记录），需人工核对后再处置；本工具对该行不归档、不删除、不替换。",
        "",
        _md_lines([r for r in (plan.get("rows") or []) if r.get("action") == "hold"], lambda i, r: (
            f"#{i} | 原因={r.get('reason')} | 大小={int(r.get('size') or 0) / 1024 ** 3:.3f} GiB | 路径={r.get('path')}"
        )),
        "## 跳过未动",
        "",
        _md_lines([r for r in (plan.get("rows") or []) if r.get("action") == "skip"], lambda i, r: (
            f"#{i} | 原因={r.get('reason')} | 路径={r.get('path')}"
        )),
        "## 完整明细",
        "",
        "逐条归档/识别/属性明细见同目录 `plan.csv` 与 `plan.json`。",
        "",
    ]
    return "\n".join(lines)


def write_plan_report(run_dir: Path, plan: dict) -> Path:
    report = Path(run_dir) / "report.md"
    report.write_text(build_plan_report(plan), encoding="utf-8")
    return report


def append_exec_report(run_dir: Path, plan: dict | None, summary: dict) -> Path:
    report = Path(run_dir) / "report.md"
    s = summary or {}
    counts = s.get("counts") or {}
    carried = s.get("skip_files_carried_to_recycle") or {}
    carried_count = int(carried.get("count", s.get("skip_files_carried_count", 0)) or 0)
    carried_bytes = int(carried.get("bytes", s.get("skip_files_carried_bytes", 0)) or 0)
    if carried.get("GiB") is not None:
        carried_gib = float(carried.get("GiB") or 0)
    else:
        carried_gib = carried_bytes / 1024 ** 3
    lines = [
        "",
        "---",
        "",
        "## 执行结果",
        "",
        f"- 完成时间：{s.get('finished_at')}；状态：{'成功' if not s.get('errors') else '存在错误'}",
        f"- 耗时：{s.get('duration_seconds')} 秒；API 调用：{s.get('api_calls')} 次；移动重试：{s.get('move_retries')} 次",
        f"- 归档完成：{counts.get('archive_files_done', 0)}/{counts.get('archive_files_total', 0)}",
        f"- 回收完成：{counts.get('trash_done', 0)}/{counts.get('trash_total', 0)}；识别失败迁入：{counts.get('failed_done', 0)}/{counts.get('failed_total', 0)}",
        f"- 广告小视频剔除（固定 50 MiB）：{counts.get('ad_excluded_trash_done', s.get('ad_excluded_trash_done', 0))}/{counts.get('ad_excluded_trash_total', s.get('ad_excluded_trash_count', 0))}，{int(s.get('ad_excluded_trash_bytes', counts.get('ad_excluded_trash_bytes', 0)) or 0)} B（{float(s.get('ad_excluded_trash_GiB', counts.get('ad_excluded_trash_GiB', 0)) or 0):.3f} GiB）",
        f"- 低阈值剔除（可选阈值）：{counts.get('below_threshold_trash_done', 0)}/{counts.get('below_threshold_trash_total', 0)}，{int(s.get('below_threshold_trash_bytes', counts.get('below_threshold_trash_bytes', 0)) or 0)} B（{float(s.get('below_threshold_trash_GiB', counts.get('below_threshold_trash_GiB', 0)) or 0):.3f} GiB）",
        f"- 随空目录回收的附属文件：{carried_count} 个 / {carried_gib:.3f} GiB（明细见 actions.jsonl / exec_summary.json）",
        f"- 错误：{json.dumps(scrub_obj(s.get('errors') or []), ensure_ascii=False) if s.get('errors') else '无'}",
        "",
        "### 移入回收站的番号视频",
        "",
        _md_lines(s.get("trash_numbered_videos") or [], lambda i, it: (
            f"#{i} | {it.get('number')} | {it.get('size_GiB')} GiB | 原因={it.get('reason')} | "
            f"{'已移入' if it.get('done', True) else '未完成'} | 原路径={it.get('path')}"
        )),
        "### 被替换并移入回收站的旧档视频",
        "",
        _md_lines(s.get("replaced_numbered_videos") or [], lambda i, it: (
            f"#{i} | {it.get('number')} | {it.get('size_GiB')} GiB | 原因={it.get('reason')} | "
            f"{'已移入' if it.get('done', True) else '未完成'} | 原路径={it.get('path')} | 新目标={it.get('new_target')}"
        )),
        "### 迁入识别失败目录",
        "",
        _md_lines(s.get("failed_items") or [], lambda i, it: (
            f"#{i} | {it.get('reason')} | {int(it.get('size') or 0) / 1024 ** 3:.3f} GiB | "
            f"{'已迁入' if it.get('done') else '未完成'} | 原路径={it.get('path')} | 目标={it.get('target')}"
        )),
        "### 执行错误",
        "",
        _md_lines(s.get("errors") or [], lambda i, e: f"#{i} | {scrub_secrets(e)}"),
        "",
    ]
    text = "".join(lines)
    if report.exists():
        with report.open("a", encoding="utf-8") as fh:
            fh.write("\n" + text)
    else:
        report.write_text("# MDx整理工具 运行报告\n" + text, encoding="utf-8")
    return report


def write_repair_report(run_dir: Path, plan: dict, summary: dict | None = None) -> Path:
    report = Path(run_dir) / "report.md"
    c = plan.get("counts") or {}
    lines = [
        "# MDx整理工具 修复报告",
        "",
        f"- 生成时间：{datetime.now().astimezone().isoformat(timespec='seconds')}",
        f"- 已整理根：{plan.get('dest_root')}",
        f"- 计数：{json.dumps(c, ensure_ascii=False)}",
        "",
        "## 人工复核项",
        "",
        _md_lines(plan.get("holds") or [], lambda i, h: f"#{i} | {h.get('folder_rel')} | 原因={h.get('reason')}"),
        "## 待改名目录",
        "",
        _md_lines(plan.get("renames") or [], lambda i, it: (
            f"#{i} | {it.get('parent_rel')}/{it.get('old_name')} → {it.get('new_name')}"
        )),
    ]
    if summary is not None:
        lines += [
            "",
            "## 执行结果",
            "",
            f"- 状态：{summary.get('status')}",
            f"- 本次改名：{summary.get('renamed_now', 0)}；已提前完成：{summary.get('already_done', 0)}；历史库更新：{summary.get('history_updated', 0)}",
            f"- 历史库备份：{summary.get('backup_path') or '无'}",
            f"- 错误/待复核：{json.dumps(scrub_obj(summary.get('errors') or []), ensure_ascii=False) if summary.get('errors') else '无'}",
            "",
        ]
    report.write_text("\n".join(lines), encoding="utf-8")
    return report
