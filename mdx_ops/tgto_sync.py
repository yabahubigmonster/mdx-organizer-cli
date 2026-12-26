"""整理后通知 TgtoDrive 立即同步指定手动同步组（仅标准库，Python 3.10+）。

状态标注：本钩子为**过渡功能，已冻结**——不再维护、不新增功能/轮询重试/子命令；
后续由 TgtoDrive 通用「STRM 变更守卫」插件替代。
现有功能与行为保持不变。

- 触发接口：``POST {base_url}/api/manual-strm-groups/run``，请求体
  ``{"provider": "123", "id": "<组ID>"}``。同步组必须由使用者在 TgtoDrive
  「手动 STRM 同步」中手动创建并配置好；CLI 不创建、不修改、不删除任何组。
- 只读查询组：``GET {base_url}/api/manual-strm-groups?provider=123``，由
  ``list_manual_groups`` 提供给 ``tgto-groups`` 命令，供使用者查到组 ID 后指定。
- 只触发一次：不重试（避免重复提交后台任务）、不轮询等待；成功时返回 ``task_id``。
- HTTP 409 表示该同步组正在执行，或同网盘已有同步任务：视为“同步正在进行”，
  本次停手不再触发，结果标记 ``busy=True``（消息说明已停手未触发，同样不重试）。
- 返回结构化 dict，不向外抛网络/解析异常；结果字段为
  ``attempted`` / ``ok`` / ``status`` / ``busy`` / ``task_id`` / ``message`` / ``group_id``；
  结果中永不出现 Token、Authorization 原始请求头。
"""
from __future__ import annotations

import http.client
import json
import socket
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .http_safety import build_no_redirect_opener
from .privacy import redact_url_credentials, safe_error, scrub_secrets

GROUP_RUN_PATH = "/api/manual-strm-groups/run"
GROUPS_PATH = "/api/manual-strm-groups"
PROVIDER = "123"
CONNECT_TIMEOUT_SECONDS = 5.0
READ_TIMEOUT_SECONDS = 20.0
RESPONSE_SNIPPET_LIMIT = 200
RESULT_FILENAME = "tgto_sync.json"
MAX_GROUP_ID_LENGTH = 128


class _SplitTimeoutHTTPConnection(http.client.HTTPConnection):
    """连接阶段使用 connect_timeout，连接建立后把套接字超时切换为 read_timeout。"""

    def __init__(self, host: str, *, connect_timeout: float, read_timeout: float, **kwargs: Any):
        kwargs.pop("timeout", None)
        super().__init__(host, timeout=connect_timeout, **kwargs)
        self._mdx_read_timeout = read_timeout

    def connect(self) -> None:
        super().connect()
        if self.sock is not None:
            self.sock.settimeout(self._mdx_read_timeout)


class _SplitTimeoutHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS 版本：TLS 握手计入连接超时，握手完成后切换为读取超时。"""

    def __init__(self, host: str, *, connect_timeout: float, read_timeout: float, **kwargs: Any):
        kwargs.pop("timeout", None)
        super().__init__(host, timeout=connect_timeout, **kwargs)
        self._mdx_read_timeout = read_timeout

    def connect(self) -> None:
        super().connect()
        if self.sock is not None:
            self.sock.settimeout(self._mdx_read_timeout)


class _SplitTimeoutHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, connect_timeout: float, read_timeout: float):
        super().__init__()
        self._connect_timeout = connect_timeout
        self._read_timeout = read_timeout

    def _open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        def factory(host: str, **kwargs: Any) -> http.client.HTTPConnection:
            kwargs.pop("timeout", None)
            return _SplitTimeoutHTTPConnection(
                host, connect_timeout=self._connect_timeout,
                read_timeout=self._read_timeout, **kwargs,
            )

        return self.do_open(factory, req)

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self._open(req)


class _SplitTimeoutHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, connect_timeout: float, read_timeout: float, **kwargs: Any):
        super().__init__(**kwargs)
        self._connect_timeout = connect_timeout
        self._read_timeout = read_timeout

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        def factory(host: str, **kwargs: Any) -> http.client.HTTPConnection:
            kwargs.pop("timeout", None)
            return _SplitTimeoutHTTPSConnection(
                host, connect_timeout=self._connect_timeout,
                read_timeout=self._read_timeout, **kwargs,
            )

        extra: dict[str, Any] = {}
        context = getattr(self, "_context", None)
        if context is not None:
            extra["context"] = context
        check_hostname = getattr(self, "_check_hostname", None)
        if check_hostname is not None:
            extra["check_hostname"] = check_hostname
        return self.do_open(factory, req, **extra)


def _open_request(req: urllib.request.Request, connect_timeout: float, read_timeout: float):
    opener = build_no_redirect_opener(
        _SplitTimeoutHTTPHandler(connect_timeout, read_timeout),
        _SplitTimeoutHTTPSHandler(connect_timeout, read_timeout),
    )
    return opener.open(req, timeout=read_timeout)


def should_trigger_tgto_sync(summary: Any) -> bool:
    """仅当整理成功（无 errors）且本次有归档新增或旧档替换完成时返回 True。"""
    if not isinstance(summary, dict):
        return False
    if summary.get("errors"):
        return False
    counts = summary.get("counts") or {}
    if not isinstance(counts, dict):
        return False
    try:
        archive_done = int(counts.get("archive_files_done") or 0)
        replace_done = int(counts.get("replace_done") or 0)
    except (TypeError, ValueError):
        return False
    return archive_done > 0 or replace_done > 0


def group_id_problem(value: Any) -> str:
    """校验同步组 ID；合法返回空串，否则返回中文说明（不依赖网络）。"""
    group_id = str(value or "").strip()
    if not group_id:
        return "tgto_group_id（或环境变量 TGTODRIVE_GROUP_ID）未配置"
    if len(group_id) > MAX_GROUP_ID_LENGTH or any(ord(ch) <= 32 or ord(ch) == 127 for ch in group_id):
        return f"tgto_group_id 非法：须为 1~{MAX_GROUP_ID_LENGTH} 个字符且不含空白/控制字符"
    return ""


def _sanitize(text: Any, secret_vals: list[str]) -> str:
    cleaned = scrub_secrets(str(text or ""), secrets=secret_vals)
    cleaned = redact_url_credentials(cleaned)
    return cleaned.strip()


def _snippet(text: Any, secret_vals: list[str]) -> str:
    cleaned = _sanitize(text, secret_vals)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > RESPONSE_SNIPPET_LIMIT:
        cleaned = cleaned[:RESPONSE_SNIPPET_LIMIT]
    return cleaned


def _result(*, attempted: bool, ok: bool, status: int | None, task_id: str,
            message: str, group_id: str, busy: bool = False) -> dict:
    return {
        "attempted": bool(attempted),
        "ok": bool(ok),
        "status": status,
        "busy": bool(busy),
        "task_id": str(task_id or ""),
        "message": str(message or ""),
        "group_id": str(group_id or ""),
    }


def _connection_problem(cfg: Any) -> str:
    """校验 base_url 与 token；合法返回空串。"""
    problems: list[str] = []
    base_url = str(getattr(cfg, "tgto_base_url", "") or "").strip().rstrip("/")
    if not base_url:
        problems.append("tgto_base_url（或环境变量 TGTODRIVE_BASE_URL）未配置")
    elif not (base_url.startswith("http://") or base_url.startswith("https://")):
        problems.append("tgto_base_url 必须以 http:// 或 https:// 开头")
    if not str(getattr(cfg, "tgto_token", "") or ""):
        problems.append("tgto_token（或环境变量 TGTODRIVE_TOKEN）未配置")
    return "；".join(problems)


def _config_problem(cfg: Any) -> str:
    problems: list[str] = []
    conn = _connection_problem(cfg)
    if conn:
        problems.append(conn)
    group_problem = group_id_problem(getattr(cfg, "tgto_group_id", "") or "")
    if group_problem:
        problems.append(group_problem)
    return "；".join(problems)


def _extract_task_id(payload: dict, secret_vals: list[str]) -> str:
    candidates: list[Any] = []
    for key in ("task_id", "taskId"):
        candidates.append(payload.get(key))
    data = payload.get("data")
    if isinstance(data, dict):
        for key in ("task_id", "taskId", "id"):
            candidates.append(data.get(key))
    result = payload.get("result")
    if isinstance(result, dict):
        for key in ("task_id", "id"):
            candidates.append(result.get(key))
    for val in candidates:
        if val is None or isinstance(val, bool):
            continue
        text = _sanitize(str(val).strip(), secret_vals)
        if text:
            return text[:128]
    return ""


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return True
    low = str(exc).lower()
    return "timed out" in low or "timeout" in low


def _network_error_message(exc: BaseException, secret_vals: list[str], privacy: bool,
                           connect_timeout: float, read_timeout: float) -> str:
    if _is_timeout_error(exc):
        return (
            f"请求 TgtoDrive 超时（连接约 {connect_timeout:g} 秒 / "
            f"读取约 {read_timeout:g} 秒超时限制）"
        )
    reason: Any = getattr(exc, "reason", None) or exc
    if privacy:
        return f"请求 TgtoDrive 失败：{safe_error(str(reason) or type(reason).__name__)}"
    detail = _sanitize(str(reason) or type(reason).__name__, secret_vals)
    return f"请求 TgtoDrive 失败：{detail}"[:300]


def trigger_strm_sync(cfg: Any, *, privacy: bool = False, secrets: Any = None,
                      connect_timeout: float | None = None,
                      read_timeout: float | None = None) -> dict:
    """触发一次 TgtoDrive 手动同步组的“立即同步”；返回结构化结果，绝不向外抛异常。

    result 字段：attempted / ok / status / busy / task_id / message / group_id。
    失败时 ``ok=False``；配置不完整时不发请求（``attempted=False``）并给出中文说明。
    HTTP 409 视为“同步正在进行”：``attempted=True``、``ok=False``、``status=409``、
    ``busy=True``，消息说明本次已停手未触发，不重试；其余失败 ``busy=False``。
    """
    token = str(getattr(cfg, "tgto_token", "") or "")
    group_id = str(getattr(cfg, "tgto_group_id", "") or "").strip()
    secret_vals = [str(s) for s in (secrets or []) if str(s or "")]
    if token and token not in secret_vals:
        secret_vals.append(token)
    ct = float(connect_timeout if connect_timeout is not None else CONNECT_TIMEOUT_SECONDS)
    rt = float(read_timeout if read_timeout is not None else READ_TIMEOUT_SECONDS)

    try:
        problem = _config_problem(cfg)
        if problem:
            msg = _sanitize(f"配置不完整或非法：{problem}；未发送同步请求", secret_vals)
            return _result(attempted=False, ok=False, status=None, task_id="",
                           message=msg, group_id=group_id)

        base_url = str(getattr(cfg, "tgto_base_url", "") or "").strip().rstrip("/")
        body = {"provider": PROVIDER, "id": group_id}
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            base_url + GROUP_RUN_PATH,
            data=data,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        status: int | None = None
        raw_text = ""
        try:
            with _open_request(req, ct, rt) as resp:
                status = int(getattr(resp, "status", 0) or resp.getcode())
                raw_text = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            try:
                raw_text = exc.read().decode("utf-8", errors="replace")
            except Exception:
                raw_text = ""
            detail = _snippet(raw_text, secret_vals)
            if status == 409:
                msg = "检测到 TgtoDrive 同步正在进行，本次已停手未触发（HTTP 409）"
                if detail:
                    msg += f"：{detail}"
                return _result(attempted=True, ok=False, status=409, task_id="",
                               message=_sanitize(msg, secret_vals), group_id=group_id, busy=True)
            msg = f"TgtoDrive 返回 HTTP {status}" + (f"：{detail}" if detail else "")
            return _result(attempted=True, ok=False, status=status, task_id="",
                           message=_sanitize(msg, secret_vals), group_id=group_id)
        except Exception as exc:
            msg = _network_error_message(exc, secret_vals, privacy, ct, rt)
            return _result(attempted=True, ok=False, status=status, task_id="",
                           message=_sanitize(msg, secret_vals), group_id=group_id)

        detail = _snippet(raw_text, secret_vals)
        if status is None or not (200 <= status < 300):
            msg = f"TgtoDrive 返回 HTTP {status}" + (f"：{detail}" if detail else "")
            return _result(attempted=True, ok=False, status=status, task_id="",
                           message=_sanitize(msg, secret_vals), group_id=group_id)

        parsed: Any = None
        try:
            parsed = json.loads(raw_text) if raw_text.strip() else None
        except (ValueError, TypeError):
            parsed = None
        if not isinstance(parsed, dict):
            msg = f"TgtoDrive 返回 HTTP {status}，但响应不是有效 JSON 对象" + (f"：{detail}" if detail else "")
            return _result(attempted=True, ok=False, status=status, task_id="",
                           message=_sanitize(msg, secret_vals), group_id=group_id)

        if parsed.get("success") is False:
            biz = str(parsed.get("message") or parsed.get("error") or "").strip()
            msg = f"TgtoDrive 返回 HTTP {status} 但业务失败" + (f"：{_snippet(biz, secret_vals)}" if biz else "")
            return _result(attempted=True, ok=False, status=status, task_id="",
                           message=_sanitize(msg, secret_vals), group_id=group_id)

        task_id = _extract_task_id(parsed, secret_vals)
        if task_id:
            msg = f"已触发 TgtoDrive 同步组立即同步（组ID={group_id}，task_id={task_id}）"
        else:
            msg = f"已触发 TgtoDrive 同步组立即同步（组ID={group_id}，响应未返回 task_id）"
        return _result(attempted=True, ok=True, status=status, task_id=task_id,
                       message=_sanitize(msg, secret_vals), group_id=group_id)
    except Exception as exc:  # 兜底：钩子结果永不向外抛异常
        msg = _network_error_message(exc, secret_vals, privacy, ct, rt)
        return _result(attempted=False, ok=False, status=None, task_id="",
                       message=_sanitize(msg, secret_vals), group_id=group_id)


def _text_field(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def extract_manual_groups(payload: Any) -> list[dict] | None:
    """从 GET /api/manual-strm-groups 响应中提取同步组列表；结构不符返回 None。"""
    groups_val: Any = None
    if isinstance(payload, dict):
        containers: list[dict] = [payload]
        for key in ("data", "result"):
            inner = payload.get(key)
            if isinstance(inner, dict):
                containers.append(inner)
        for container in containers:
            if isinstance(container.get("groups"), list):
                groups_val = container.get("groups")
                break
    elif isinstance(payload, list):
        groups_val = payload
    if not isinstance(groups_val, list):
        return None
    groups: list[dict] = []
    for item in groups_val:
        if not isinstance(item, dict):
            continue
        groups.append({
            "id": _text_field(item.get("id") or item.get("group_id")),
            "provider": _text_field(item.get("provider")),
            "folder_id": _text_field(item.get("folder_id")),
            "folder_name": _text_field(item.get("folder_name") or item.get("name")),
            "strm_dir": _text_field(item.get("strm_dir")),
        })
    return groups


def list_manual_groups(cfg: Any, *, secrets: Any = None,
                       connect_timeout: float | None = None,
                       read_timeout: float | None = None) -> dict:
    """只读查询 TgtoDrive 手动同步组（provider=123）；返回 {ok, status, groups, message}。"""
    token = str(getattr(cfg, "tgto_token", "") or "")
    secret_vals = [str(s) for s in (secrets or []) if str(s or "")]
    if token and token not in secret_vals:
        secret_vals.append(token)
    ct = float(connect_timeout if connect_timeout is not None else CONNECT_TIMEOUT_SECONDS)
    rt = float(read_timeout if read_timeout is not None else READ_TIMEOUT_SECONDS)

    def _out(ok: bool, status: int | None, groups: list[dict], message: str) -> dict:
        return {"ok": bool(ok), "status": status, "groups": groups,
                "message": _sanitize(message, secret_vals)}

    try:
        problem = _connection_problem(cfg)
        if problem:
            return _out(False, None, [], f"配置不完整或非法：{problem}；未发送查询请求")
        base_url = str(getattr(cfg, "tgto_base_url", "") or "").strip().rstrip("/")
        req = urllib.request.Request(
            f"{base_url}{GROUPS_PATH}?provider={PROVIDER}",
            headers={"Authorization": f"Bearer {token}"},
            method="GET",
        )
        status: int | None = None
        raw_text = ""
        try:
            with _open_request(req, ct, rt) as resp:
                status = int(getattr(resp, "status", 0) or resp.getcode())
                raw_text = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            try:
                raw_text = exc.read().decode("utf-8", errors="replace")
            except Exception:
                raw_text = ""
            detail = _snippet(raw_text, secret_vals)
            msg = f"TgtoDrive 返回 HTTP {status}" + (f"：{detail}" if detail else "")
            return _out(False, status, [], msg)
        except Exception as exc:
            msg = _network_error_message(exc, secret_vals, False, ct, rt)
            return _out(False, status, [], msg)

        detail = _snippet(raw_text, secret_vals)
        if status is None or not (200 <= status < 300):
            msg = f"TgtoDrive 返回 HTTP {status}" + (f"：{detail}" if detail else "")
            return _out(False, status, [], msg)
        try:
            parsed: Any = json.loads(raw_text) if raw_text.strip() else None
        except (ValueError, TypeError):
            parsed = None
        if parsed is None:
            msg = f"TgtoDrive 返回 HTTP {status}，但响应不是有效 JSON" + (f"：{detail}" if detail else "")
            return _out(False, status, [], msg)
        if isinstance(parsed, dict) and parsed.get("success") is False:
            biz = str(parsed.get("message") or parsed.get("error") or "").strip()
            msg = f"TgtoDrive 返回 HTTP {status} 但业务失败" + (f"：{_snippet(biz, secret_vals)}" if biz else "")
            return _out(False, status, [], msg)
        groups = extract_manual_groups(parsed)
        if groups is None:
            msg = "TgtoDrive 响应结构异常（未找到 groups 列表）" + (f"：{detail}" if detail else "")
            return _out(False, status, [], msg)
        return _out(True, status, groups, f"已查询 TgtoDrive 手动同步组（provider={PROVIDER}）共 {len(groups)} 个")
    except Exception as exc:  # 兜底：查询结果永不向外抛异常
        msg = _network_error_message(exc, secret_vals, False, ct, rt)
        return _out(False, None, [], msg)


def write_sync_result(run_dir: Any, result: dict) -> bool:
    """把脱敏后的触发结果写入 run_dir/tgto_sync.json；任何失败静默返回 False。

    白名单字段：attempted / ok / status / busy / task_id / message / group_id。
    """
    try:
        base = Path(run_dir)
        if not base.is_dir():
            return False
        safe = {
            "attempted": bool(result.get("attempted")),
            "ok": bool(result.get("ok")),
            "status": result.get("status"),
            "busy": bool(result.get("busy")),
            "task_id": str(result.get("task_id") or ""),
            "message": str(result.get("message") or ""),
            "group_id": str(result.get("group_id") or ""),
        }
        (base / RESULT_FILENAME).write_text(
            json.dumps(safe, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return True
    except Exception:
        return False
