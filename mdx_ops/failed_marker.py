"""识别失败文件名标记协议（纯函数，无网络/无副作用）。

所有识别失败视频在迁入 failed_root 或原地保留前，文件名前统一加固定前缀，
保留原文件名不变；匹配外挂字幕同步使用视频最终名前缀与语言余段。

约定：
- 前缀只加一次；已带可识别前缀的文件再次出现时，不重复加前缀。
- 扫描/分类时凭前缀直接恢复失败原因，跳过番号解析与规格探测。
- 标记只允许使用跨平台合法字符（不含 `/ \\ : * ? " < > |`）。
"""
from __future__ import annotations

FAILED_NAME_PREFIXES: dict[str, str] = {
    "number_unrecognized": "[失败-番号无法识别] ",
    "number_unsupported_ext": "[失败-格式不支持] ",
    "not_video_container": "[失败-非视频容器] ",
    "no_video_stream": "[失败-无视频流] ",
    "probe_invalid_data": "[失败-数据无法解析] ",
    "probe_timeout": "[失败-探测超时] ",
    "probe_missing_raw_url": "[失败-缺少下载链接] ",
    "probe_network_error": "[失败-网络或读取失败] ",
    "probe_tool_error": "[失败-探测工具异常] ",
    "resolution_probe_unknown": "[失败-分辨率未知] ",
    "resolution_manual_review": "[失败-分辨率无法分档] ",
}
FAILED_PREFIX_TO_REASON: dict[str, str] = {v: k for k, v in FAILED_NAME_PREFIXES.items()}


def failed_marker_prefix(reason: str) -> str:
    """返回失败原因对应的固定文件名前缀；未知原因抛错，避免写入无约定标记。"""
    prefix = FAILED_NAME_PREFIXES.get(str(reason or ""))
    if not prefix:
        raise ValueError(f"未知识别失败原因，无法生成文件名标记：{reason!r}")
    return prefix


def split_failed_marker(name: str) -> tuple[str | None, str]:
    """若文件名以约定失败前缀开头，返回 (reason, 原文件名)；否则 (None, 原文件名)。"""
    raw = str(name or "")
    for prefix, reason in FAILED_PREFIX_TO_REASON.items():
        if raw.startswith(prefix):
            return reason, raw[len(prefix):]
    return None, raw


def is_failed_marked(name: str) -> bool:
    reason, _ = split_failed_marker(name)
    return reason is not None


def failed_marked_name(name: str, reason: str) -> str:
    """给原名加失败原因前缀；若已带任一失败前缀，原样返回，避免重复标记。"""
    existing, _ = split_failed_marker(name)
    if existing is not None:
        return str(name)
    return f"{failed_marker_prefix(reason)}{name}"