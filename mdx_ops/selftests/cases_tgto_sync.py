"""离线自测：TgtoDrive 同步组立即同步钩子（本地回环假 TgtoDrive + 假 OpenList，不联网）。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import threading
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .. import cli
from ..config import Config, save_config_document
from ..tgto_sync import (
    GROUP_RUN_PATH,
    RESULT_FILENAME,
    _network_error_message,
    extract_manual_groups,
    group_id_problem,
    list_manual_groups,
    should_trigger_tgto_sync,
    trigger_strm_sync,
    write_sync_result,
)
from .cases_workflow import _FakeTTYStdin, _non_tty_stdin
from .cli_support import IsolatedHome as _EnvGuard
from .cli_support import invoke_cli as _invoke
from .cli_support import write_test_config
from .fake_openlist import FakeOpenListServer

OL_TOKEN = "OL_TEST_TOKEN_7k2m9q"
TGTO_TOKEN = "TGTO_TEST_TOKEN_4b7c9e"
TGTO_GROUP_ID = "grp-demo-0001"
TGTO_GROUP_NAME = "示例组"
TGTO_FOLDER_ID = "123456789"
TGTO_STRM_DIR = "/app/strm/云盘"
TGTO_URL_EXAMPLE = "http://tgto-drive.local:12366"
TGTO_RUN_PATH = GROUP_RUN_PATH


class _FakeTgtoServer:
    """可编程的最小 TgtoDrive HTTP 服务：记录 GET/POST 请求并按 responder 返回响应。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict] = []
        self.responder: Any = None
        self.groups: list[dict] = [
            {"id": TGTO_GROUP_ID, "provider": "123", "folder_id": TGTO_FOLDER_ID,
             "folder_name": TGTO_GROUP_NAME, "strm_dir": TGTO_STRM_DIR},
        ]
        app = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, fmt, *args):  # noqa: A003 - 静默测试日志
                pass

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                if self.command == "POST":
                    try:
                        body: Any = json.loads(raw.decode("utf-8")) if raw else None
                    except Exception:
                        body = raw.decode("utf-8", errors="replace")
                else:
                    body = None
                record = {
                    "method": self.command,
                    "path": self.path,
                    "body": body,
                    "raw_body": raw,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                }
                with app.lock:
                    app.requests.append(record)
                responder = app.responder
                if responder is not None:
                    result = responder(record)
                elif self.command == "GET":
                    result = (200, {"success": True, "groups": list(app.groups), "tasks": {}})
                else:
                    result = (202, {"success": True, "task_id": "task-abc-001", "message": "已提交"})
                if result is None:
                    try:
                        self.send_response(204)
                        self.end_headers()
                    except OSError:
                        pass
                    return
                status, payload = result
                if isinstance(payload, (bytes, bytearray)):
                    out = bytes(payload)
                elif isinstance(payload, str):
                    out = payload.encode("utf-8")
                else:
                    out = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                except OSError:
                    pass

            do_GET = _handle
            do_POST = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.02), daemon=True,
        )

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        host_text = host.decode("ascii", errors="replace") if isinstance(host, bytes) else str(host)
        return f"http://{host_text}:{int(port)}"

    def start(self) -> _FakeTgtoServer:
        self.thread.start()
        return self

    def stop(self) -> None:
        try:
            self.server.shutdown()
        finally:
            self.server.server_close()
            self.thread.join(timeout=5)

    def __enter__(self) -> _FakeTgtoServer:
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False

    def reset(self) -> None:
        with self.lock:
            self.requests.clear()

    def snapshot_requests(self) -> list[dict]:
        with self.lock:
            return list(self.requests)


def _tgto_cfg(base_url: str = "", token: str = "", group_id: Any = "",
              enabled: bool = False, **overrides: Any) -> Config:
    params: dict[str, Any] = dict(
        base_url="http://127.0.0.1:5244", token=OL_TOKEN,
        source_root="/盘/待整理", dest_root="/盘/已整理", failed_root="",
        exclude_names=[], history_db="", spec_cache="", probe_specs=False,
        tgto_sync_enabled=enabled, tgto_base_url=base_url, tgto_token=token,
        tgto_group_id=group_id,
    )
    params.update(overrides)
    return Config(**params)


def _free_port_url() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


def _run_tgto_sync_test(check):
    _tgto_should_trigger_tests(check)
    _tgto_group_id_tests(check)
    _tgto_http_success_tests(check)
    _tgto_http_failure_tests(check)
    _tgto_list_groups_tests(check)
    _tgto_config_tests(check)
    _tgto_config_cli_tests(check)
    _tgto_cli_gating_tests(check)
    _tgto_cli_organize_tests(check)
    _tgto_result_file_tests(check)
    _tgto_skip_warning_tests(check)


# ---------------- 1. 触发条件判断 ----------------
def _tgto_should_trigger_tests(check):
    check(should_trigger_tgto_sync(None) is False, "summary=None 不应触发")
    check(should_trigger_tgto_sync({}) is False, "空 summary 不应触发")
    check(should_trigger_tgto_sync({"errors": [], "counts": {}}) is False, "无计数变更不应触发")
    check(should_trigger_tgto_sync({"errors": [], "counts": {"skip_count": 3, "hold_count": 1,
                                                             "trash_done": 2}}) is False,
          "仅 skip/hold/回收清理不应触发 TgtoDrive 同步")
    check(should_trigger_tgto_sync({"errors": [], "counts": {
        "failed_done": 2, "failed_total": 2, "archive_files_done": 0, "replace_done": 0}}) is False,
        "仅识别失败迁入不应触发 TgtoDrive 同步")
    check(should_trigger_tgto_sync({"errors": [], "counts": {"archive_files_done": 1}}) is True,
          "archive_files_done>0 应触发")
    check(should_trigger_tgto_sync({"errors": [], "counts": {"archive_files_done": 0, "replace_done": 2}}) is True,
          "replace_done>0 应触发")
    check(should_trigger_tgto_sync({"errors": [], "counts": {"archive_files_done": "2"}}) is True,
          "archive_files_done 为数字字符串也应触发")
    check(should_trigger_tgto_sync({"errors": ["boom"], "counts": {"archive_files_done": 5}}) is False,
          "errors 非空时即使有归档也不应触发")
    check(should_trigger_tgto_sync({"errors": [], "counts": {"replace_done": 0, "archive_files_done": 0}}) is False,
          "计数均为 0 不应触发")


# ---------------- 1b. 组 ID 校验 ----------------
def _tgto_group_id_tests(check):
    check(group_id_problem(TGTO_GROUP_ID) == "", f"合法组ID不应报错: {group_id_problem(TGTO_GROUP_ID)!r}")
    check(group_id_problem("  " + TGTO_GROUP_ID + "  ") == "", "两侧空白应去掉后视为合法")
    for bad, label in (("", "空"), ("grp abc", "含空格"), ("grp\tx", "含制表符"),
                       ("grp\nx", "含换行"), ("g" * 129, "超长")):
        problem = group_id_problem(bad)
        check("tgto_group_id" in problem, f"非法组ID（{label}）应返回含 tgto_group_id 的说明: {problem!r}")
    check("tgto_group_id" in group_id_problem(""), "缺组 ID 的说明应提及 tgto_group_id")


# ---------------- 2. HTTP 成功路径 ----------------
def _tgto_http_success_tests(check):
    with _FakeTgtoServer() as srv:
        cfg = _tgto_cfg(base_url=srv.url + "/", token=TGTO_TOKEN, group_id="  " + TGTO_GROUP_ID + "  ",
                        enabled=True)
        check(cfg.tgto_group_id == TGTO_GROUP_ID, f"Config 应去除组 ID 两侧空白: {cfg.tgto_group_id!r}")
        res = trigger_strm_sync(cfg, privacy=False, secrets=[OL_TOKEN])
        reqs = srv.snapshot_requests()
        check(res.get("ok") is True and res.get("attempted") is True and res.get("status") == 202
              and res.get("busy") is False and res.get("task_id") == "task-abc-001"
              and res.get("group_id") == TGTO_GROUP_ID,
              f"202+task_id 应判定成功并带 group_id: {res!r}")
        check("组ID=" + TGTO_GROUP_ID in str(res.get("message") or "")
              and "task_id=task-abc-001" in str(res.get("message") or ""),
              f"成功消息应含组ID 与 task_id: {res.get('message')!r}")
        check(len(reqs) == 1, f"成功路径应只发一次 POST: {len(reqs)}")
        if reqs:
            r = reqs[0]
            check(r["method"] == "POST" and r["path"] == "/api/manual-strm-groups/run",
                  f"请求方法/路径异常: {r['method']} {r['path']}")
            check(r["headers"].get("authorization") == f"Bearer {TGTO_TOKEN}",
                  f"Authorization 头异常: {r['headers'].get('authorization')!r}")
            check(r["headers"].get("content-type") == "application/json",
                  f"Content-Type 应为 application/json: {r['headers'].get('content-type')!r}")
            check(r["body"] == {"provider": "123", "id": TGTO_GROUP_ID},
                  f"请求体应恰为 provider/id（同步组立即同步）: {r['body']!r}")
        check(TGTO_TOKEN not in json.dumps(res, ensure_ascii=False),
              f"结果 dict 不得包含 Token: {res!r}")

        # 嵌套 task_id / data.id / 无 task_id 均算成功
        for payload, expected, label in (
            ({"data": {"task_id": "nested-1"}}, "nested-1", "data.task_id"),
            ({"data": {"id": 77}}, "77", "data.id"),
            ({"success": True, "message": "ok"}, "", "无 task_id"),
        ):
            srv.reset()
            srv.responder = lambda record, p=payload: (202, p)
            res = trigger_strm_sync(cfg, privacy=False, secrets=[])
            ok_flag = res.get("ok") is True and res.get("attempted") is True
            check(ok_flag and res.get("task_id") == expected,
                  f"响应 {label} 应成功且 task_id={expected!r}: {res!r}")
        srv.responder = None


# ---------------- 3. 失败路径 ----------------
def _tgto_http_failure_tests(check):
    with _FakeTgtoServer() as srv:
        cfg = _tgto_cfg(base_url=srv.url, token=TGTO_TOKEN, group_id=TGTO_GROUP_ID, enabled=True)

        # 非 2xx（500）：消息含状态码与截断片段，且脱敏 token
        srv.reset()
        srv.responder = lambda record: (500, f"server boom {TGTO_TOKEN} " + "X" * 600)
        res = trigger_strm_sync(cfg, privacy=False, secrets=[OL_TOKEN])
        check(res.get("ok") is False and res.get("attempted") is True and res.get("status") == 500
              and res.get("busy") is False,
              f"HTTP 500 应判定失败且 busy=False: {res!r}")
        msg = str(res.get("message") or "")
        check("500" in msg and "server boom" in msg,
              f"失败消息应含 HTTP 状态码与响应片段: {msg!r}")
        check("X" * 250 not in msg and len(msg) <= 400,
              f"响应片段应截断到 200 字以内: len={len(msg)}")
        check(TGTO_TOKEN not in msg and TGTO_TOKEN not in json.dumps(res, ensure_ascii=False),
              f"失败结果不得泄露 Token: {res!r}")

        # 非 JSON 响应（即使 2xx）
        srv.reset()
        srv.responder = lambda record: (200, "<html>bad gateway</html>")
        res = trigger_strm_sync(cfg, privacy=False, secrets=[])
        check(res.get("ok") is False and res.get("status") == 200 and res.get("busy") is False
              and "JSON" in str(res.get("message") or "") and "html" in str(res.get("message") or ""),
              f"非 JSON 响应应失败并给出说明: {res!r}")

        # 2xx + success=false 业务失败
        srv.reset()
        srv.responder = lambda record: (202, {"success": False, "message": "group not found"})
        res = trigger_strm_sync(cfg, privacy=False, secrets=[])
        check(res.get("ok") is False and res.get("status") == 202 and res.get("busy") is False
              and "group not found" in str(res.get("message") or ""),
              f"success=false 应判定失败: {res!r}")

        # 409 冲突：视为同步正在进行，本次停手未触发；不重试
        srv.reset()
        srv.responder = lambda record: (409, {"success": False, "message": "sync already running"})
        res = trigger_strm_sync(cfg, privacy=False, secrets=[])
        busy_msg = str(res.get("message") or "")
        check(res.get("ok") is False and res.get("attempted") is True and res.get("status") == 409
              and res.get("busy") is True,
              f"HTTP 409 应判定为 busy 且 ok=False: {res!r}")
        check("正在进行" in busy_msg and "409" in busy_msg and "已停手未触发" in busy_msg
              and "sync already running" in busy_msg,
              f"HTTP 409 消息应说明同步正在进行并附带响应片段: {busy_msg!r}")
        check(len(srv.snapshot_requests()) == 1,
              f"HTTP 409 不重试，只应发 1 次请求: reqs={len(srv.snapshot_requests())}")

        # 409 响应体含 token 时消息与结果必须脱敏
        srv.reset()
        srv.responder = lambda record: (409, f"running {TGTO_TOKEN}")
        res = trigger_strm_sync(cfg, privacy=False, secrets=[])
        busy_dump = json.dumps(res, ensure_ascii=False)
        check(res.get("busy") is True and res.get("status") == 409
              and TGTO_TOKEN not in busy_dump and "正在进行" in str(res.get("message") or ""),
              f"HTTP 409 响应体中的 token 必须脱敏: {res!r}")
        srv.reset()

        # 服务端回显带凭据 URL 与 token 时消息必须脱敏
        srv.responder = lambda record: (
            500, f"token={TGTO_TOKEN} url=http://alice:s3cretpw@{srv.url.split('//')[1]}/x")
        res = trigger_strm_sync(cfg, privacy=False, secrets=[OL_TOKEN])
        dumped = json.dumps(res, ensure_ascii=False)
        check("s3cretpw" not in dumped and TGTO_TOKEN not in dumped and "alice" not in dumped,
              f"错误片段中的凭据/token 必须脱敏: {res!r}")

        # 隐私模式下失败消息仍脱敏且不含 token
        res_p = trigger_strm_sync(cfg, privacy=True, secrets=[OL_TOKEN])
        dumped_p = json.dumps(res_p, ensure_ascii=False)
        check(res_p.get("ok") is False and TGTO_TOKEN not in dumped_p and "s3cretpw" not in dumped_p,
              f"隐私模式失败结果应脱敏: {res_p!r}")
        srv.responder = None

    # 配置缺失/非法：不发请求，给出中文说明，不抛异常
    with _FakeTgtoServer() as srv:
        cases = (
            ("缺 base_url", dict(base_url="", token=TGTO_TOKEN, group_id=TGTO_GROUP_ID), "tgto_base_url"),
            ("base_url 非法", dict(base_url="ftp://x", token=TGTO_TOKEN, group_id=TGTO_GROUP_ID), "http://"),
            ("缺 token", dict(base_url=srv.url, token="", group_id=TGTO_GROUP_ID), "tgto_token"),
            ("缺 group_id", dict(base_url=srv.url, token=TGTO_TOKEN, group_id=""), "tgto_group_id"),
            ("group_id 含空白", dict(base_url=srv.url, token=TGTO_TOKEN, group_id="grp abc"), "tgto_group_id"),
            ("group_id 含控制字符", dict(base_url=srv.url, token=TGTO_TOKEN, group_id="grp\nx"), "tgto_group_id"),
            ("group_id 过长", dict(base_url=srv.url, token=TGTO_TOKEN, group_id="g" * 129), "tgto_group_id"),
        )
        for label, kwargs, expect_text in cases:
            srv.reset()
            cfg = _tgto_cfg(enabled=True, **kwargs)
            res = trigger_strm_sync(cfg, privacy=False, secrets=[])
            check(res.get("attempted") is False and res.get("ok") is False
                  and res.get("busy") is False
                  and expect_text in str(res.get("message") or "")
                  and TGTO_TOKEN not in json.dumps(res, ensure_ascii=False),
                  f"{label} 应跳过请求并给出明确中文说明: {res!r}")
        check(not srv.snapshot_requests(), "配置缺失/非法时不得发出任何 HTTP 请求")

    # 端口拒绝连接：不抛异常、不重试、消息脱敏
    refused_url = _free_port_url()
    cfg = _tgto_cfg(base_url=refused_url, token=TGTO_TOKEN, group_id=TGTO_GROUP_ID, enabled=True)
    res = trigger_strm_sync(cfg, privacy=False, secrets=[])
    check(res.get("attempted") is True and res.get("ok") is False and res.get("status") is None
          and res.get("busy") is False
          and bool(str(res.get("message") or "")) and TGTO_TOKEN not in json.dumps(res, ensure_ascii=False),
          f"连接被拒绝应返回失败结果且不抛异常: {res!r}")

    # 读取超时：服务端延迟响应，客户端用短读取超时；文案必须反映实际传入的超时值（不再写死 5/20）
    with _FakeTgtoServer() as slow_srv:
        def slow_responder(record):
            threading.Event().wait(0.6)
            return 202, {"success": True, "task_id": "late"}

        slow_srv.responder = slow_responder
        cfg = _tgto_cfg(base_url=slow_srv.url, token=TGTO_TOKEN, group_id=TGTO_GROUP_ID, enabled=True)
        res = trigger_strm_sync(cfg, privacy=False, secrets=[], connect_timeout=1.5, read_timeout=0.15)
        msg = str(res.get("message") or "")
        check(res.get("attempted") is True and res.get("ok") is False and res.get("status") is None
              and "超时" in msg and TGTO_TOKEN not in json.dumps(res, ensure_ascii=False),
              f"读取超时应返回失败结果且消息标明超时: {res!r}")
        check("0.15 秒" in msg and "1.5 秒" in msg and "20 秒" not in msg,
              f"超时提示应显示实际传入的 connect/read 超时值: {msg!r}")

    # 超时文案单元：默认值显示 5/20，自定义值显示自定义值
    default_msg = _network_error_message(TimeoutError("timed out"), [], False, 5.0, 20.0)
    check("5 秒" in default_msg and "20 秒" in default_msg,
          f"默认超时文案应为 5/20 秒: {default_msg!r}")
    custom_msg = _network_error_message(TimeoutError("timed out"), [], False, 2.5, 7.5)
    check("2.5 秒" in custom_msg and "7.5 秒" in custom_msg,
          f"自定义超时文案应跟随传入参数: {custom_msg!r}")


# ---------------- 3b. 手动同步组只读查询 ----------------
def _tgto_list_groups_tests(check):
    # 响应解析单元（顶层 groups / data.groups / result.groups / 顶层数组 / 缺 groups / 非数组）
    sample = [{"id": "g1", "provider": "123", "folder_id": 123456789, "folder_name": "A",
               "strm_dir": "/app/strm/云盘", "extra": "drop"}]
    for payload, label in (
        ({"success": True, "groups": sample, "tasks": {}}, "顶层 groups"),
        ({"data": {"groups": sample}}, "data.groups"),
        ({"result": {"groups": sample}}, "result.groups"),
        (sample, "顶层数组"),
    ):
        got = extract_manual_groups(payload)
        check(got is not None and len(got) == 1 and got[0] == {
            "id": "g1", "provider": "123", "folder_id": "123456789", "folder_name": "A",
            "strm_dir": "/app/strm/云盘"},
            f"extract_manual_groups 应解析 {label} 并规范化字段: {got!r}")
    check(extract_manual_groups({"success": True, "tasks": {}}) is None,
          "响应缺少 groups 列表应返回 None")
    check(extract_manual_groups("not-a-dict") is None, "非对象响应应返回 None")
    skipped = extract_manual_groups({"groups": [None, "x", {"id": 7, "folder_id": 9.0}]})
    check(skipped is not None and len(skipped) == 1 and skipped[0]["id"] == "7"
          and skipped[0]["folder_id"] == "9",
          f"组列表应跳过非对象项并把数字字段转字符串: {skipped!r}")

    with _FakeTgtoServer() as srv:
        cfg = _tgto_cfg(base_url=srv.url + "/", token=TGTO_TOKEN, group_id=TGTO_GROUP_ID, enabled=False)
        res = list_manual_groups(cfg, secrets=[OL_TOKEN])
        reqs = srv.snapshot_requests()
        check(res.get("ok") is True and res.get("status") == 200 and len(res.get("groups") or []) == 1,
              f"list_manual_groups 应成功返回同步组: {res!r}")
        group = (res.get("groups") or [{}])[0]
        check(group.get("id") == TGTO_GROUP_ID and group.get("folder_id") == TGTO_FOLDER_ID
              and group.get("folder_name") == TGTO_GROUP_NAME and group.get("strm_dir") == TGTO_STRM_DIR,
              f"组字段异常: {group!r}")
        check(TGTO_TOKEN not in json.dumps(res, ensure_ascii=False), "查询结果不得包含 token")
        check(len(reqs) == 1 and reqs[0]["method"] == "GET"
              and reqs[0]["path"] == "/api/manual-strm-groups?provider=123"
              and reqs[0]["headers"].get("authorization") == f"Bearer {TGTO_TOKEN}",
              f"查询组应为 GET /api/manual-strm-groups?provider=123 带 Bearer: {reqs!r}")
        check("共 1 个" in str(res.get("message") or ""), f"查询成功消息应含组数量: {res.get('message')!r}")

        # 失败路径：HTTP 401 / 非 JSON / success=false / 缺 groups / 配置缺失
        srv.reset()
        srv.responder = lambda record: (401, {"success": False, "message": "unauthorized"})
        res = list_manual_groups(cfg, secrets=[])
        check(res.get("ok") is False and res.get("status") == 401
              and "401" in str(res.get("message") or "") and "unauthorized" in str(res.get("message") or "")
              and len(srv.snapshot_requests()) == 1,
              f"GET 401 应失败且不重试: {res!r}")
        srv.responder = lambda record: (200, "<html>oops</html>")
        res = list_manual_groups(cfg, secrets=[])
        check(res.get("ok") is False and "JSON" in str(res.get("message") or ""),
              f"查询返回非 JSON 应失败: {res!r}")
        srv.responder = lambda record: (200, {"success": False, "message": "bad provider"})
        res = list_manual_groups(cfg, secrets=[])
        check(res.get("ok") is False and "bad provider" in str(res.get("message") or ""),
              f"查询 success=false 应失败: {res!r}")
        srv.responder = lambda record: (200, {"success": True, "tasks": {}})
        res = list_manual_groups(cfg, secrets=[])
        check(res.get("ok") is False and "groups" in str(res.get("message") or ""),
              f"响应缺 groups 列表应失败并说明: {res!r}")
        srv.reset()
        srv.responder = None
        bad_cfg = _tgto_cfg(base_url=srv.url, token="")
        res = list_manual_groups(bad_cfg, secrets=[])
        check(res.get("ok") is False and "tgto_token" in str(res.get("message") or "")
              and not srv.snapshot_requests(),
              f"缺 token 查询应跳过请求并说明: {res!r}")
        bad_cfg2 = _tgto_cfg(base_url="", token=TGTO_TOKEN)
        res = list_manual_groups(bad_cfg2, secrets=[])
        check(res.get("ok") is False and "tgto_base_url" in str(res.get("message") or ""),
              f"缺 base_url 查询应跳过请求并说明: {res!r}")

    # tgto-groups CLI：表格输出 / --json / 空组 / 失败退出码 / 不泄露 token
    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()
        with _EnvGuard(base / "home"):
            with _FakeTgtoServer() as srv:
                cfg_path = base / "cfg.json"
                _cli_cfg(cfg_path, base, "http://127.0.0.1:9", srv.url, tgto_sync_enabled=False)
                rc, out, err, _ = _invoke(["tgto-groups", "--config", str(cfg_path)])
                check(rc == 0 and TGTO_GROUP_ID in out and TGTO_GROUP_NAME in out
                      and TGTO_FOLDER_ID in out and TGTO_STRM_DIR in out
                      and "provider=123" in out and "共 1 个" in out,
                      f"tgto-groups 应列出组 ID/名称/目录: rc={rc} out={out[:400]!r} err={err[:200]!r}")
                check("config-tgto --tgto-group-id" in out and "CLI 不创建/修改/删除组" in out,
                      f"tgto-groups 应提示如何指定组且说明不建组: {out[-300:]!r}")
                check(TGTO_TOKEN not in out and TGTO_TOKEN not in err, "tgto-groups 输出不得含 token")

                rc, out_j, err_j, _ = _invoke(["tgto-groups", "--config", str(cfg_path), "--json"])
                doc_j = json.loads(out_j) if out_j.strip() else {}
                check(rc == 0 and doc_j.get("ok") is True and doc_j.get("provider") == "123"
                      and len(doc_j.get("groups") or []) == 1
                      and doc_j["groups"][0].get("id") == TGTO_GROUP_ID
                      and TGTO_TOKEN not in out_j,
                      f"tgto-groups --json 输出异常: rc={rc} out={out_j[:300]!r} err={err_j[:200]!r}")

                srv.groups = []
                srv.reset()
                rc, out_e, err_e, _ = _invoke(["tgto-groups", "--config", str(cfg_path)])
                check(rc == 0 and "没有 provider=123 的手动同步组" in out_e and "CLI 不会创建组" in out_e,
                      f"tgto-groups 空组应提示先手动建组: rc={rc} out={out_e[:300]!r}")

                srv.responder = lambda record: (401, {"success": False, "message": "unauthorized"})
                rc, out_f, err_f, _ = _invoke(["tgto-groups", "--config", str(cfg_path)])
                check(rc == 1 and "查询 TgtoDrive 同步组失败" in err_f and "401" in err_f
                      and TGTO_TOKEN not in out_f + err_f,
                      f"tgto-groups 失败应返回 1 并输出脱敏错误: rc={rc} err={err_f[:300]!r}")
                srv.responder = None

                # 缺 base_url 配置：不发请求并给出明确错误
                no_cfg = base / "no_tgto.json"
                _cli_cfg(no_cfg, base, "http://127.0.0.1:9", "", tgto_sync_enabled=False,
                         tgto_base_url="", tgto_token="")
                srv.reset()
                rc, out_n, err_n, _ = _invoke(["tgto-groups", "--config", str(no_cfg)])
                check(rc == 1 and "tgto_base_url" in err_n and not srv.snapshot_requests(),
                      f"tgto-groups 配置缺失应失败且不发请求: rc={rc} err={err_n[:300]!r}")


# ---------------- 4. 配置字段 / 环境变量 / 加密落盘 / config-init / config-set-dirs ----------------
def _tgto_config_tests(check):
    # 默认值 + to_public_dict 不含 tgto 字段
    cfg = _tgto_cfg()
    check(cfg.tgto_sync_enabled is False and cfg.tgto_base_url == "" and cfg.tgto_token == ""
          and cfg.tgto_group_id == "",
          "tgto 配置字段默认应为关闭/空")
    check(not hasattr(cfg, "tgto_folder_id") and not hasattr(cfg, "tgto_strm_dir"),
          "旧目录模式字段 tgto_folder_id / tgto_strm_dir 应已移除")
    pub = cfg.to_public_dict()
    check(not any("tgto" in str(k).lower() for k in pub)
          and TGTO_TOKEN not in json.dumps(pub, ensure_ascii=False),
          f"to_public_dict 不应包含 tgto 字段或令牌: {sorted(pub)}")

    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()
        home = base / "home"
        with _EnvGuard(home):
            # 旧配置缺 tgto 键时正常加载，全部默认关闭/空
            old_cfg_file = base / "old_config.json"
            old_doc = {
                "base_url": "http://127.0.0.1:5244", "token": "OLD-OL-PLAIN",
                "source_root": "/盘/待整理", "dest_root": "/盘/已整理", "failed_root": "",
                "history_db": "off", "spec_cache": "off", "probe_specs": False,
            }
            old_cfg_file.write_text(json.dumps(old_doc, ensure_ascii=False, indent=2), encoding="utf-8")
            loaded_old = Config.load(str(old_cfg_file), use_env=False)
            check(loaded_old.tgto_sync_enabled is False and loaded_old.tgto_base_url == ""
                  and loaded_old.tgto_token == "" and loaded_old.tgto_group_id == "",
                  "缺 tgto 键的旧配置应默认关闭/空并可正常加载")

            # 新字段加载：base_url 去尾部 /、group_id 去空白
            cfg_file = base / "config.json"
            doc = {
                "base_url": "http://127.0.0.1:5244", "token": OL_TOKEN,
                "source_root": "/盘/待整理", "dest_root": "/盘/已整理", "failed_root": "",
                "history_db": "off", "spec_cache": "off", "probe_specs": False,
                "tgto_sync_enabled": True,
                "tgto_base_url": TGTO_URL_EXAMPLE + "/",
                "tgto_group_id": "  " + TGTO_GROUP_ID + "  ",
                "tgto_token": TGTO_TOKEN,
            }
            save_config_document(cfg_file, doc)
            text = cfg_file.read_text(encoding="utf-8")
            raw = json.loads(text)
            check(TGTO_TOKEN not in text and '"tgto_token"' not in text
                  and isinstance(raw.get("tgto_token_enc"), str) and raw["tgto_token_enc"],
                  "保存后 tgto_token 应加密为 tgto_token_enc 且无明文字段")
            loaded = Config.load(str(cfg_file), use_env=False)
            check(loaded.tgto_sync_enabled is True
                  and loaded.tgto_base_url == TGTO_URL_EXAMPLE
                  and loaded.tgto_group_id == TGTO_GROUP_ID
                  and loaded.tgto_token == TGTO_TOKEN,
                  f"Config.load 应正确加载 tgto 字段并解密 tgto_token: {loaded.tgto_group_id!r}")
            check(raw.get("config_version") == 2, "配置版本保持为 2")

            # profile 下 tgto_token 也加密，profile 可覆盖顶层 tgto_token
            prof_secret = "TGTO-PROF-PLAINTEXT-BBBB2222"
            doc_prof = json.loads(text)
            doc_prof["profiles"] = {"bt": {"dest_root": "/盘/已整理bt", "tgto_token": prof_secret}}
            save_config_document(cfg_file, doc_prof)
            prof_text = cfg_file.read_text(encoding="utf-8")
            prof_raw = json.loads(prof_text)
            prof_bt = (prof_raw.get("profiles") or {}).get("bt") or {}
            check(prof_secret not in prof_text and '"tgto_token"' not in prof_text
                  and isinstance(prof_bt.get("tgto_token_enc"), str),
                  "profiles 下的明文 tgto_token 也应加密为 tgto_token_enc")
            check(Config.load(str(cfg_file), profile="bt", use_env=False).tgto_token == prof_secret,
                  "profile 声明的 tgto_token 应可解密并覆盖顶层")
            check(Config.load(str(cfg_file), use_env=False).tgto_token == TGTO_TOKEN,
                  "顶层 tgto_token 解密不受 profile 影响")

            # 环境变量覆盖优先级（env 优先于配置；空环境变量视作未设置；use_env=False 忽略）
            saved_env: dict[str, str | None] = {}
            env_over = {
                "TGTODRIVE_BASE_URL": "http://env-tgto.local:12366",
                "TGTODRIVE_TOKEN": "ENV-TGTO-TOKEN-CCCC3333",
                "TGTODRIVE_GROUP_ID": "env-group-777",
                "TGTODRIVE_STRM_SYNC": "on",
            }
            try:
                for k, v in env_over.items():
                    saved_env[k] = os.environ.get(k)
                    os.environ[k] = v
                cfg_env = Config.load(str(cfg_file))
                check(cfg_env.tgto_sync_enabled is True
                      and cfg_env.tgto_base_url == "http://env-tgto.local:12366"
                      and cfg_env.tgto_token == "ENV-TGTO-TOKEN-CCCC3333"
                      and cfg_env.tgto_group_id == "env-group-777",
                      f"TGTODRIVE_* 环境变量应优先于配置: {cfg_env.tgto_base_url} {cfg_env.tgto_group_id}")
                cfg_noenv = Config.load(str(cfg_file), use_env=False)
                check(cfg_noenv.tgto_base_url == TGTO_URL_EXAMPLE and cfg_noenv.tgto_token == TGTO_TOKEN
                      and cfg_noenv.tgto_group_id == TGTO_GROUP_ID,
                      "use_env=False 时应忽略 TGTODRIVE_* 环境变量")
                os.environ["TGTODRIVE_STRM_SYNC"] = "off"
                check(Config.load(str(cfg_file)).tgto_sync_enabled is False,
                      "TGTODRIVE_STRM_SYNC=off 应覆盖配置里的开启状态")
                os.environ["TGTODRIVE_STRM_SYNC"] = "on"
                os.environ["TGTODRIVE_BASE_URL"] = ""
                check(Config.load(str(cfg_file)).tgto_base_url == TGTO_URL_EXAMPLE,
                      "空环境变量视作未设置，应回退配置值")
            finally:
                for k, old in saved_env.items():
                    if old is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = old

            # 连续保存产生的备份不含明文 tgto_token，且无 .tmp/.validate.tmp 残留
            second_secret = "TGTO-SECOND-PLAINTEXT-DDDD4444"
            doc2 = {k: v for k, v in raw.items() if k not in ("profiles", "tgto_token_enc")}
            doc2["tgto_token"] = second_secret
            save_config_document(cfg_file, doc2)
            save_config_document(cfg_file, doc2)
            baks = sorted(base.glob("config.json.bak_*"))
            check(len(baks) >= 3, f"连续保存应累计生成备份: {len(baks)}")
            for bp in baks:
                btext = bp.read_text(encoding="utf-8")
                check(TGTO_TOKEN not in btext and prof_secret not in btext and second_secret not in btext
                      and '"tgto_token"' not in btext,
                      f"备份 {bp.name} 不得包含明文 tgto_token")
            check(not list(base.glob("*.tmp")) and not list(base.glob("*.validate.tmp")),
                  "保存后不应残留 .tmp / .validate.tmp 文件")
            check(Config.load(str(cfg_file), use_env=False).tgto_token == second_secret,
                  "连续保存后仍应能解密最新 tgto_token")

            # 旧格式明文 tgto_token 兼容读取，经保存自动升级为密文；备份也不含明文
            legacy_file = base / "legacy_config.json"
            legacy_secret = "TGTO-LEGACY-PLAINTEXT-EEEE5555"
            legacy_doc = {
                "base_url": "http://127.0.0.1:5244", "token": "LEGACY-OL-PLAIN",
                "source_root": "/盘/待整理", "dest_root": "/盘/已整理", "failed_root": "",
                "history_db": "off", "spec_cache": "off", "probe_specs": False,
                "tgto_token": legacy_secret,
            }
            legacy_file.write_text(json.dumps(legacy_doc, ensure_ascii=False, indent=2), encoding="utf-8")
            legacy_cfg = Config.load(str(legacy_file), use_env=False)
            check(legacy_cfg.tgto_token == legacy_secret, "旧格式明文 tgto_token 应可兼容读取")
            with contextlib.redirect_stdout(io.StringIO()):
                cli.cmd_privacy(Namespace(config=str(legacy_file), profile=None, state="on"))
            upgraded_text = legacy_file.read_text(encoding="utf-8")
            upgraded = json.loads(upgraded_text)
            check(legacy_secret not in upgraded_text and '"tgto_token"' not in upgraded_text
                  and isinstance(upgraded.get("tgto_token_enc"), str)
                  and Config.load(str(legacy_file), use_env=False).tgto_token == legacy_secret,
                  "旧格式明文 tgto_token 经一次保存后应升级为加密格式")
            legacy_baks = sorted(base.glob("legacy_config.json.bak_*"))
            check(len(legacy_baks) == 1 and legacy_secret not in legacy_baks[0].read_text(encoding="utf-8")
                  and "tgto_token_enc" in legacy_baks[0].read_text(encoding="utf-8"),
                  "旧格式配置被覆盖时备份也必须是不含明文的加密版本")

            # tgto_token_enc 损坏不阻断 Config.load（按未配置处理，触发时给出警告）
            broken_file = base / "broken_tgto.json"
            broken_doc = json.loads(cfg_file.read_text(encoding="utf-8"))
            broken_doc["tgto_token_enc"] = "bogus:v1:not-a-real-cipher"
            broken_file.write_text(json.dumps(broken_doc, ensure_ascii=False, indent=2), encoding="utf-8")
            broken_cfg = Config.load(str(broken_file), use_env=False)
            check(broken_cfg.tgto_token == "" and broken_cfg.token == OL_TOKEN
                  and broken_cfg.tgto_group_id == TGTO_GROUP_ID,
                  "tgto_token_enc 损坏不应导致 Config.load 失败，主令牌仍正常")
            broken_res = trigger_strm_sync(broken_cfg, privacy=False, secrets=[])
            check(broken_res.get("attempted") is False and "tgto_token" in str(broken_res.get("message") or ""),
                  f"tgto_token 损坏时触发应给出配置缺失提示: {broken_res!r}")

            # config-init：带 tgto 参数生成配置；终端不回显 token；--force 未传 tgto 参数时保留旧值
            init_out = base / "init" / "config.json"
            init_secret = "INIT-TGTO-PLAINTEXT-FFFF6666"
            init_args = Namespace(
                output=str(init_out), base_url="http://127.0.0.1:5244", token="INIT-OL-TOKEN",
                source_root="/盘/新待整理", dest_root="/盘/新已整理", failed_root="",
                history_db="off", spec_cache="off", ffprobe_path="auto", report_retention=0,
                force=False, confirm_change=None, history_mode=None,
                tgto_sync_enabled="on", tgto_base_url=TGTO_URL_EXAMPLE,
                tgto_token=init_secret, tgto_group_id=TGTO_GROUP_ID,
            )
            out_buf = io.StringIO()
            with _non_tty_stdin(), contextlib.redirect_stdout(out_buf):
                rc = cli.cmd_config_init(init_args)
            init_text = init_out.read_text(encoding="utf-8")
            init_raw = json.loads(init_text)
            check(rc == 0 and init_out.exists() and init_secret not in out_buf.getvalue(),
                  f"config-init --tgto-token 不得在终端回显 token: rc={rc} out={out_buf.getvalue()[:200]!r}")
            check(init_secret not in init_text and '"tgto_token"' not in init_text
                  and isinstance(init_raw.get("tgto_token_enc"), str)
                  and init_raw.get("tgto_sync_enabled") is True
                  and init_raw.get("tgto_base_url") == TGTO_URL_EXAMPLE
                  and init_raw.get("tgto_group_id") == TGTO_GROUP_ID
                  and "tgto_folder_id" not in init_raw and "tgto_strm_dir" not in init_raw,
                  f"config-init 应保存 tgto 字段并加密 token（只留 group_id）: {init_raw.get('tgto_group_id')}")
            init_cfg = Config.load(str(init_out), use_env=False)
            check(init_cfg.tgto_sync_enabled is True and init_cfg.tgto_token == init_secret
                  and init_cfg.tgto_group_id == TGTO_GROUP_ID,
                  "config-init 后 Config.load 应还原 tgto 配置与令牌")
            enc_before = init_raw.get("tgto_token_enc")

            # --force 且不传任何 tgto 参数（旧 Namespace 无这些属性）→ 保留旧 tgto 配置
            force_args = Namespace(
                output=str(init_out), base_url="http://127.0.0.1:5244", token="INIT-OL-TOKEN",
                source_root="/盘/新待整理", dest_root="/盘/新已整理", failed_root="",
                history_db="off", spec_cache="off", ffprobe_path="auto", report_retention=0,
                force=True, confirm_change=None, history_mode=None,
            )
            with _non_tty_stdin(), contextlib.redirect_stdout(io.StringIO()):
                rc_force = cli.cmd_config_init(force_args)
            forced_raw = json.loads(init_out.read_text(encoding="utf-8"))
            check(rc_force == 0 and forced_raw.get("tgto_sync_enabled") is True
                  and forced_raw.get("tgto_base_url") == TGTO_URL_EXAMPLE
                  and forced_raw.get("tgto_group_id") == TGTO_GROUP_ID
                  and forced_raw.get("tgto_token_enc") == enc_before
                  and init_secret not in init_out.read_text(encoding="utf-8"),
                  "--force 未传 tgto 参数时应保留旧 tgto 配置与密文令牌")
            check(Config.load(str(init_out), use_env=False).tgto_token == init_secret,
                  "--force 保留后仍能解密原 tgto_token")

            # 新配置不传 tgto 参数（旧 Namespace）→ 默认关闭/空
            plain_out = base / "init_plain.json"
            plain_args = Namespace(
                output=str(plain_out), base_url="http://127.0.0.1:5244", token="INIT-OL-TOKEN",
                source_root="/盘/新待整理", dest_root="/盘/新已整理", failed_root="",
                history_db="off", spec_cache="off", ffprobe_path="auto", report_retention=0,
                force=False, confirm_change=None, history_mode=None,
            )
            with _non_tty_stdin(), contextlib.redirect_stdout(io.StringIO()):
                rc_plain = cli.cmd_config_init(plain_args)
            plain_cfg = Config.load(str(plain_out), use_env=False)
            check(rc_plain == 0 and plain_cfg.tgto_sync_enabled is False
                  and plain_cfg.tgto_base_url == "" and plain_cfg.tgto_token == ""
                  and plain_cfg.tgto_group_id == "",
                  "config-init 未传 tgto 参数时应默认关闭且字段为空，不得变成必填")

            # config-init 显式传非法组 ID → 拒绝且不写配置
            bad_gid_out = base / "init_bad_gid.json"
            bad_gid_args = Namespace(
                output=str(bad_gid_out), base_url="http://127.0.0.1:5244", token="INIT-OL-TOKEN",
                source_root="/盘/新待整理", dest_root="/盘/新已整理", failed_root="",
                history_db="off", spec_cache="off", ffprobe_path="auto", report_retention=0,
                force=False, confirm_change=None, history_mode=None,
                tgto_group_id="bad group id",
            )
            with _non_tty_stdin(), contextlib.redirect_stdout(io.StringIO()):
                try:
                    cli.cmd_config_init(bad_gid_args)
                    bad_gid_error = ""
                except Exception as exc:  # noqa: BLE001 - 断言具体错误文本
                    bad_gid_error = str(exc)
            check("tgto_group_id" in bad_gid_error and not bad_gid_out.exists(),
                  f"config-init 非法组 ID 应拒绝且不写配置: {bad_gid_error!r}")

            # TTY 回归：tgto 字段不做任何交互提问——旧式 Namespace（无 tgto_* 属性）在 TTY 下
            # 必须成功且不从 stdin 读取任何内容（防止 input()/getpass()/ask() 再次引入 EOFError）
            tty_out = base / "init_tty.json"
            tty_args = Namespace(
                output=str(tty_out), base_url="http://127.0.0.1:5244", token="INIT-OL-TOKEN",
                source_root="/盘/新待整理", dest_root="/盘/新已整理", failed_root="",
                history_db="off", spec_cache="off", ffprobe_path="auto", report_retention=0,
                force=False, confirm_change=None, history_mode=None,
            )
            fake_tty = _FakeTTYStdin("")
            original_stdin = sys.stdin
            sys.stdin = fake_tty
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    rc_tty = cli.cmd_config_init(tty_args)
                check(rc_tty == 0 and tty_out.exists(), "TTY 下 config-init（无 tgto 参数）应成功")
                check(fake_tty.tell() == 0,
                      f"config-init 的 tgto 选项不得从 TTY stdin 读取输入: 读取了 {fake_tty.tell()} 字符")
            finally:
                sys.stdin = original_stdin
            tty_cfg = Config.load(str(tty_out), use_env=False)
            check(tty_cfg.tgto_sync_enabled is False and tty_cfg.tgto_base_url == ""
                  and tty_cfg.tgto_token == "" and tty_cfg.tgto_group_id == "",
                  "TTY 下未传 tgto 参数应默认关闭/空，不进入交互提问")

            # TTY + --force 旧式 Namespace（无 tgto_* 属性）：保留旧 tgto 配置且同样不读 stdin
            fake_tty2 = _FakeTTYStdin("")
            sys.stdin = fake_tty2
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    rc_tty_force = cli.cmd_config_init(
                        Namespace(**{**vars(force_args), "output": str(init_out)})
                    )
                check(rc_tty_force == 0 and fake_tty2.tell() == 0,
                      f"TTY 下 --force 保留旧 tgto 配置不得读取 stdin: rc={rc_tty_force} tell={fake_tty2.tell()}")
            finally:
                sys.stdin = original_stdin
            tty_force_cfg = Config.load(str(init_out), use_env=False)
            check(tty_force_cfg.tgto_sync_enabled is True and tty_force_cfg.tgto_token == init_secret
                  and tty_force_cfg.tgto_base_url == TGTO_URL_EXAMPLE
                  and tty_force_cfg.tgto_group_id == TGTO_GROUP_ID,
                  "TTY 下 --force 未传 tgto 参数应保留旧 tgto 配置与令牌")

            # config-set-dirs 保留 tgto 字段（含加密令牌）且不丢失
            set_file = base / "setdirs_config.json"
            set_doc = json.loads(init_out.read_text(encoding="utf-8"))
            set_doc["tgto_token_enc"] = enc_before
            set_file.write_text(json.dumps(set_doc, ensure_ascii=False, indent=2), encoding="utf-8")
            set_args = Namespace(
                config=str(set_file), profile=None, source_root="/盘/再改待整理",
                dest_root=None, failed_root=None, confirm_change="确认修改目录", history_mode=None,
            )
            with contextlib.redirect_stdout(io.StringIO()):
                rc_set = cli.cmd_config_set_dirs(set_args)
            set_raw = json.loads(set_file.read_text(encoding="utf-8"))
            set_text = set_file.read_text(encoding="utf-8")
            check(rc_set == 0 and set_raw.get("source_root") == "/盘/再改待整理",
                  f"config-set-dirs 应成功修改 source_root: rc={rc_set}")
            check(set_raw.get("tgto_sync_enabled") is True
                  and set_raw.get("tgto_base_url") == TGTO_URL_EXAMPLE
                  and set_raw.get("tgto_group_id") == TGTO_GROUP_ID
                  and set_raw.get("tgto_token_enc") == enc_before
                  and init_secret not in set_text,
                  f"config-set-dirs 不得丢失 tgto 字段或泄露明文 token: {set_raw.get('tgto_token_enc')!r}")
            set_cfg = Config.load(str(set_file), use_env=False)
            check(set_cfg.tgto_token == init_secret and set_cfg.tgto_group_id == TGTO_GROUP_ID,
                  "config-set-dirs 后 tgto 配置与令牌仍可读取")


# ---------------- 4b. config-tgto 独立命令 ----------------
def _tgto_config_cli_tests(check):
    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()
        with _EnvGuard(base / "home"):
            cfg_path = base / "cfg.json"
            _cli_cfg(cfg_path, base, "http://127.0.0.1:9", TGTO_URL_EXAMPLE, tgto_sync_enabled=False,
                     tgto_group_id="")
            before_doc = json.loads(cfg_path.read_text(encoding="utf-8"))

            # 只设组 ID 与开关：保留 OpenList 令牌与目录，不改动它们
            rc, out, err, _ = _invoke(["config-tgto", "--config", str(cfg_path),
                                       "--tgto-group-id", TGTO_GROUP_ID, "--tgto-sync-enabled", "on"])
            after_doc = json.loads(cfg_path.read_text(encoding="utf-8"))
            check(rc == 0 and "已更新 TgtoDrive 同步钩子配置" in out
                  and "tgto_group_id" in out and "tgto_sync_enabled" in out,
                  f"config-tgto 应成功更新并汇报字段: rc={rc} out={out[:300]!r} err={err[:300]!r}")
            check("CLI 不创建/修改 TgtoDrive 同步组" in out and "tgto-groups" in out,
                  f"config-tgto 应提示需手动建组与查组: {out[-300:]!r}")
            check(after_doc.get("tgto_group_id") == TGTO_GROUP_ID and after_doc.get("tgto_sync_enabled") is True
                  and after_doc.get("token_enc") == before_doc.get("token_enc")
                  and after_doc.get("source_root") == before_doc.get("source_root")
                  and after_doc.get("dest_root") == before_doc.get("dest_root")
                  and after_doc.get("base_url") == before_doc.get("base_url")
                  and TGTO_TOKEN not in json.dumps(after_doc, ensure_ascii=False),
                  f"config-tgto 只应更新 tgto 字段，保留其它配置: {after_doc.get('tgto_group_id')!r}")
            check(any(p.name.startswith("cfg.json.bak_") for p in base.iterdir()),
                  "config-tgto 更新前应生成配置备份")
            loaded = Config.load(str(cfg_path), use_env=False)
            check(loaded.tgto_group_id == TGTO_GROUP_ID and loaded.tgto_sync_enabled is True
                  and loaded.tgto_token == TGTO_TOKEN and loaded.token == OL_TOKEN,
                  "config-tgto 后 Config.load 应能读到更新后的组 ID 与原令牌")

            # 单独更新 token（加密落盘、不回显）与 base_url
            new_secret = "TGTO-NEW-SECRET-9988"
            rc, out2, err2, _ = _invoke(["config-tgto", "--config", str(cfg_path),
                                         "--tgto-token", new_secret,
                                         "--tgto-base-url", TGTO_URL_EXAMPLE + "/"])
            text2 = cfg_path.read_text(encoding="utf-8")
            doc2 = json.loads(text2)
            check(rc == 0 and new_secret not in out2 and new_secret not in err2 and new_secret not in text2
                  and isinstance(doc2.get("tgto_token_enc"), str) and '"tgto_token"' not in text2
                  and doc2.get("tgto_base_url") == TGTO_URL_EXAMPLE
                  and doc2.get("tgto_group_id") == TGTO_GROUP_ID
                  and Config.load(str(cfg_path), use_env=False).tgto_token == new_secret,
                  f"config-tgto --tgto-token 应加密保存且不回显: rc={rc} err={err2[:200]!r}")

            # 清空 token（传空串）→ 后续触发提示缺 token
            rc, out_clr, _err_clr, _ = _invoke(["config-tgto", "--config", str(cfg_path), "--tgto-token", ""])
            doc_clr = json.loads(cfg_path.read_text(encoding="utf-8"))
            check(rc == 0 and "tgto_token_enc" not in doc_clr and "tgto_token" not in doc_clr
                  and Config.load(str(cfg_path), use_env=False).tgto_token == "",
                  "config-tgto --tgto-token 空串应清空令牌")

            # 参数校验：非法 group_id / 非法 base_url / 无任何参数 / 配置文件不存在
            before_bad = cfg_path.read_text(encoding="utf-8")
            for argv, expect in (
                (["config-tgto", "--config", str(cfg_path), "--tgto-group-id", "bad id"], "tgto_group_id"),
                (["config-tgto", "--config", str(cfg_path), "--tgto-base-url", "ftp://x"], "http://"),
                (["config-tgto", "--config", str(cfg_path)], "未提供要修改的项"),
            ):
                rc_b, out_b, err_b, _ = _invoke(argv)
                check(rc_b == 2 and expect in err_b + out_b,
                      f"config-tgto 非法输入应拒绝（{expect}）: rc={rc_b} out={out_b[:150]!r} err={err_b[:200]!r}")
            check(cfg_path.read_text(encoding="utf-8") == before_bad,
                  "config-tgto 参数非法时不得改写配置")
            rc_n, _o, err_n, _ = _invoke(["config-tgto", "--config", str(base / "missing.json"),
                                          "--tgto-group-id", TGTO_GROUP_ID])
            check(rc_n == 2 and "config-init" in err_n,
                  f"config-tgto 无配置时应提示先 config-init: rc={rc_n} err={err_n[:200]!r}")


# ---------------- 5. CLI 开关/门控/失败退出码/隐私 ----------------
def _cli_cfg(path: Path, base: Path, openlist_url: str, tgto_url: str, **overrides: Any) -> None:
    data: dict[str, Any] = dict(
        tgto_sync_enabled=True, tgto_base_url=tgto_url, tgto_token=TGTO_TOKEN,
        tgto_group_id=TGTO_GROUP_ID,
        runs_dir=str(base / "runs"),
    )
    data.update(overrides)
    write_test_config(path, base, openlist_url, OL_TOKEN, **data)


def _plan_and_apply(base: Path, cfg_path: Path, run_dir: Path, files: dict[str, int],
                    apply_extra: list[str] | None = None, privacy_plan: bool = False):
    with FakeOpenListServer(files=files, dirs=["/盘/已整理"]) as ol:
        # 配置里保存的是旧 OpenList 地址；测试按当前假服务重写配置（保留 tgto 配置）
        cfg_doc = _read_cfg_doc(cfg_path)
        cfg_doc["base_url"] = ol.url
        save_config_document(cfg_path, cfg_doc)
        plan_argv = ["plan", "--config", str(cfg_path), "--no-probe", "--run-dir", str(run_dir)]
        if privacy_plan:
            plan_argv.append("--privacy")
        rc_plan, out_plan, err_plan, _ = _invoke(plan_argv)
        apply_argv = ["apply", str(run_dir / "plan.json"), "--config", str(cfg_path), "--yes"]
        apply_argv += list(apply_extra or [])
        rc_apply, out_apply, err_apply, _ = _invoke(apply_argv)
        return rc_plan, out_plan, err_plan, rc_apply, out_apply, err_apply


def _read_cfg_doc(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _tgto_cli_gating_tests(check):
    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()
        with _EnvGuard(base / "home"):
            # (1) 默认关闭：plan 不触发；apply 缺 --yes 不触发；apply --yes 也不触发
            with _FakeTgtoServer() as tgto:
                cfg_path = base / "cfg_disabled.json"
                _cli_cfg(cfg_path, base, "http://127.0.0.1:9", tgto.url, tgto_sync_enabled=False)
                run_dir = base / "rd_disabled"
                rc_plan, _, _, rc_apply, out_apply, _ = _plan_and_apply(
                    base, cfg_path, run_dir, {"/盘/待整理/ABC-123-场景一.mp4": 1000},
                )
                check(rc_plan == 0 and rc_apply == 0, f"关闭开关时 plan/apply 应成功: {rc_plan}/{rc_apply}")
                check(not tgto.snapshot_requests(), "默认关闭时不应向 TgtoDrive 发请求")
                check("TgtoDrive" not in out_apply, "开关关闭时不应输出 TgtoDrive 提示")
                check(not (run_dir / RESULT_FILENAME).exists(), "开关关闭时不应写 tgto_sync.json")

                # (2) 缺 --yes：返回 2 不触发
                run2 = base / "rd_noyes"
                with FakeOpenListServer(files={"/盘/待整理/ABC-124-场景二.mp4": 500},
                                        dirs=["/盘/已整理"]) as ol:
                    cfg_doc = _read_cfg_doc(cfg_path)
                    cfg_doc["base_url"] = ol.url
                    save_config_document(cfg_path, cfg_doc)
                    rc_p, _, _, _ = _invoke(["plan", "--config", str(cfg_path), "--no-probe",
                                             "--run-dir", str(run2)])
                    rc_ny, out_ny, _, _ = _invoke(["apply", str(run2 / "plan.json"),
                                                   "--config", str(cfg_path)])
                check(rc_p == 0 and rc_ny == 2 and "未执行" in out_ny,
                      f"apply 缺 --yes 应返回 2: rc={rc_ny}")
                check(not tgto.snapshot_requests() and not (run2 / RESULT_FILENAME).exists(),
                      "apply 缺 --yes 不应触发同步或写结果文件")
                tgto.reset()

                # (3) 配置关闭但命令行 --tgto-sync-strm 强制开启 → 触发一次
                run3 = base / "rd_flag_on"
                cfg_doc = _read_cfg_doc(cfg_path)
                with FakeOpenListServer(files={"/盘/待整理/ABC-125-场景三.mp4": 800},
                                        dirs=["/盘/已整理"]) as ol:
                    cfg_doc["base_url"] = ol.url
                    save_config_document(cfg_path, cfg_doc)
                    rc_p, _, _, _ = _invoke(["plan", "--config", str(cfg_path), "--no-probe",
                                             "--run-dir", str(run3)])
                    rc_a, out_a, err_a, _ = _invoke([
                        "apply", str(run3 / "plan.json"), "--config", str(cfg_path), "--yes",
                        "--tgto-sync-strm",
                    ])
                reqs = tgto.snapshot_requests()
                check(rc_p == 0 and rc_a == 0 and len(reqs) == 1,
                      f"--tgto-sync-strm 应强制触发一次: rc={rc_a} reqs={len(reqs)} err={err_a[:200]!r}")
                check("TgtoDrive 同步组立即同步已触发：task_id=task-abc-001；组ID=" + TGTO_GROUP_ID in out_a
                      and "tgto-groups" in out_a,
                      f"触发成功输出应含 task_id 与组ID: {out_a[-300:]!r}")
                check(TGTO_TOKEN not in out_a and TGTO_TOKEN not in err_a,
                      "CLI 输出不得泄露 tgto token")
                sync_doc = json.loads((run3 / RESULT_FILENAME).read_text(encoding="utf-8"))
                check(sync_doc.get("attempted") is True and sync_doc.get("ok") is True
                      and sync_doc.get("status") == 202 and sync_doc.get("busy") is False
                      and sync_doc.get("task_id") == "task-abc-001"
                      and sync_doc.get("group_id") == TGTO_GROUP_ID
                      and TGTO_TOKEN not in json.dumps(sync_doc, ensure_ascii=False),
                      f"tgto_sync.json 内容异常或含 token: {sync_doc!r}")
                if reqs:
                    r = reqs[0]
                    check(r["path"] == "/api/manual-strm-groups/run"
                          and r["headers"].get("authorization") == f"Bearer {TGTO_TOKEN}"
                          and r["body"] == {"provider": "123", "id": TGTO_GROUP_ID},
                          f"CLI 发出的请求不符: {r['path']} {r['body']!r}")
                report_text = (run3 / "report.md").read_text(encoding="utf-8")
                summary_text = (run3 / "exec_summary.json").read_text(encoding="utf-8")
                check(TGTO_TOKEN not in report_text and TGTO_TOKEN not in summary_text,
                      "report.md/exec_summary.json 不得写入 tgto token")
                tgto.reset()

                # (4) 配置开启但 --no-tgto-sync-strm 覆盖 → 不触发、不提示、不写文件
                cfg_on = base / "cfg_on.json"
                _cli_cfg(cfg_on, base, "http://127.0.0.1:9", tgto.url, tgto_sync_enabled=True)
                run4 = base / "rd_flag_off"
                rc_plan4, out_plan4, _, rc_a4, out_a4, _ = _plan_and_apply(
                    base, cfg_on, run4, {"/盘/待整理/ABC-126-场景四.mp4": 600},
                    apply_extra=["--no-tgto-sync-strm"],
                )
                check(rc_plan4 == 0 and rc_a4 == 0 and not tgto.snapshot_requests(),
                      f"配置开启但 --no-tgto-sync-strm 不应触发请求: reqs={len(tgto.snapshot_requests())}")
                check("TgtoDrive" not in out_a4 and "TgtoDrive" not in out_plan4,
                      "强制关闭时不应输出 TgtoDrive 提示")
                check(not (run4 / RESULT_FILENAME).exists(),
                      "--no-tgto-sync-strm 不应写 tgto_sync.json")
                tgto.reset()

                # (5) 配置开启且有新增：apply --yes 自动触发一次
                run5 = base / "rd_enabled"
                rc_plan5, out_plan5, _, rc_a5, out_a5, _ = _plan_and_apply(
                    base, cfg_on, run5, {"/盘/待整理/ABC-127-场景五.mp4": 700},
                )
                check(rc_plan5 == 0 and rc_a5 == 0 and len(tgto.snapshot_requests()) == 1,
                      f"配置开启时 apply --yes 应触发一次: rc={rc_a5} reqs={len(tgto.snapshot_requests())}")
                check("TgtoDrive" not in out_plan5,
                      "plan 命令永远不触发 TgtoDrive 同步、不输出提示")
                check("TgtoDrive 同步组立即同步已触发：task_id=task-abc-001" in out_a5
                      and "组ID=" + TGTO_GROUP_ID in out_a5,
                      f"apply 成功输出应包含触发结论: {out_a5[-300:]!r}")
                tgto.reset()

                # (6) 仅识别失败迁入/跳过：无新增 → 不触发
                run6 = base / "rd_noadd"
                with FakeOpenListServer(files={"/盘/待整理/无法识别视频.mp4": 120},
                                        dirs=["/盘/已整理"]) as ol:
                    cfg_doc = _read_cfg_doc(cfg_on)
                    cfg_doc["base_url"] = ol.url
                    save_config_document(cfg_on, cfg_doc)
                    rc_p6, _, _, _ = _invoke(["plan", "--config", str(cfg_on), "--no-probe",
                                              "--run-dir", str(run6)])
                    rc_a6, out_a6, _, _ = _invoke(["apply", str(run6 / "plan.json"),
                                                   "--config", str(cfg_on), "--yes"])
                    summary6 = json.loads((run6 / "exec_summary.json").read_text(encoding="utf-8"))
                    check(rc_p6 == 0 and rc_a6 == 0
                          and summary6.get("counts", {}).get("archive_files_done") == 0
                          and summary6.get("counts", {}).get("replace_done") == 0,
                          f"仅识别失败文件时 summary 应无新增: {summary6.get('counts')}")
                    check(not tgto.snapshot_requests() and "TgtoDrive" not in out_a6
                          and not (run6 / RESULT_FILENAME).exists(),
                          "仅识别失败迁入（无新增/替换）不应触发 TgtoDrive")
                    # 第二次计划只命中已加前缀的跳过项 → 同样不触发
                    run6b = base / "rd_skip"
                    rc_p6b, _, _, _ = _invoke(["plan", "--config", str(cfg_on), "--no-probe",
                                               "--run-dir", str(run6b)])
                    rc_a6b, out_a6b, _, _ = _invoke(["apply", str(run6b / "plan.json"),
                                                     "--config", str(cfg_on), "--yes"])
                    check(rc_p6b == 0 and rc_a6b == 0 and not tgto.snapshot_requests()
                          and "TgtoDrive" not in out_a6b,
                          "只有 skip 项（无新增/替换）不应触发 TgtoDrive")
                tgto.reset()

                # (7) 开启但配置缺失/非法 → 不请求、警告、退出码仍 0
                cfg_missing = base / "cfg_missing.json"
                _cli_cfg(cfg_missing, base, "http://127.0.0.1:9", tgto.url,
                         tgto_sync_enabled=True, tgto_group_id="")
                run7 = base / "rd_missing"
                rc_plan7, _, _, rc_a7, out_a7, _ = _plan_and_apply(
                    base, cfg_missing, run7, {"/盘/待整理/ABC-128-场景七.mp4": 400},
                )
                check(rc_plan7 == 0 and rc_a7 == 0, f"钩子配置缺失时整理退出码应保持 0: {rc_a7}")
                check(not tgto.snapshot_requests(), "钩子配置缺失时不得发请求")
                check("警告：TgtoDrive 同步组立即同步未执行" in out_a7
                      and "tgto_group_id" in out_a7 and "不影响本次整理结果" in out_a7,
                      f"钩子配置缺失应输出明确警告: {out_a7[-300:]!r}")
                miss_doc = json.loads((run7 / RESULT_FILENAME).read_text(encoding="utf-8"))
                check(miss_doc.get("attempted") is False and miss_doc.get("ok") is False,
                      f"配置缺失也应写入 tgto_sync.json 供排查: {miss_doc!r}")
                tgto.reset()

                # (8) 钩子失败（HTTP 500）：整理退出码仍 0、警告不含 token、历史库照常写入
                from ..history import HistoryDB

                hist_path = base / "history.sqlite3"
                hist_before = 0
                if hist_path.exists():
                    hist_pre = HistoryDB.open_existing(str(hist_path))
                    if hist_pre is not None:
                        try:
                            hist_before = hist_pre.count()
                        finally:
                            hist_pre.close()
                tgto.responder = lambda record: (500, f"server boom {TGTO_TOKEN}")
                cfg_fail = base / "cfg_fail.json"
                _cli_cfg(cfg_fail, base, "http://127.0.0.1:9", tgto.url, tgto_sync_enabled=True)
                run8 = base / "rd_fail"
                rc_plan8, _, _, rc_a8, out_a8, err_a8 = _plan_and_apply(
                    base, cfg_fail, run8, {"/盘/待整理/ABC-129-场景八.mp4": 300},
                )
                check(rc_plan8 == 0 and rc_a8 == 0 and "执行并复核通过" in out_a8,
                      f"钩子失败不得改变整理退出码: rc={rc_a8}")
                check("警告：TgtoDrive 同步组立即同步触发失败" in out_a8 and "500" in out_a8
                      and "不影响本次整理结果" in out_a8,
                      f"钩子失败应以警告输出状态码: {out_a8[-300:]!r}")
                check(TGTO_TOKEN not in out_a8 and TGTO_TOKEN not in err_a8,
                      "钩子失败输出不得包含 token")
                fail_doc = json.loads((run8 / RESULT_FILENAME).read_text(encoding="utf-8"))
                check(fail_doc.get("attempted") is True and fail_doc.get("ok") is False
                      and fail_doc.get("status") == 500
                      and TGTO_TOKEN not in json.dumps(fail_doc, ensure_ascii=False),
                      f"失败时 tgto_sync.json 应记录状态且无 token: {fail_doc!r}")
                summary8 = json.loads((run8 / "exec_summary.json").read_text(encoding="utf-8"))
                check(summary8.get("errors") == [] and TGTO_TOKEN not in json.dumps(summary8, ensure_ascii=False),
                      "钩子失败不影响整理执行汇总")
                check(hist_path.exists(), "钩子失败不影响历史库文件生成")
                hist = HistoryDB.open_existing(str(hist_path))
                try:
                    check(hist is not None and hist.count() == hist_before + 1
                          and bool(hist.list_records(number="ABC-129")),
                          f"钩子失败不影响历史库记录: before={hist_before} "
                          f"after={hist.count() if hist else 'none'}")
                finally:
                    if hist is not None:
                        hist.close()
                tgto.responder = None
                tgto.reset()

                # (8b) 钩子忙（HTTP 409）：视为同步正在进行，只提示不警告、不重试、退出码仍 0
                tgto.responder = lambda record: (
                    409, {"success": False, "detail": "sync group is running"})
                cfg_busy = base / "cfg_busy.json"
                _cli_cfg(cfg_busy, base, "http://127.0.0.1:9", tgto.url, tgto_sync_enabled=True)
                run8b = base / "rd_busy"
                rc_plan8b, _, _, rc_a8b, out_a8b, err_a8b = _plan_and_apply(
                    base, cfg_busy, run8b, {"/盘/待整理/ABC-132-场景九.mp4": 250},
                )
                busy_reqs = tgto.snapshot_requests()
                check(rc_plan8b == 0 and rc_a8b == 0 and "执行并复核通过" in out_a8b
                      and len(busy_reqs) == 1,
                      f"HTTP 409 不得改变整理退出码且只请求一次: rc={rc_a8b} reqs={len(busy_reqs)}")
                check("提示：" in out_a8b and "正在进行" in out_a8b and "已停手未触发" in out_a8b
                      and "不影响本次整理结果" in out_a8b,
                      f"HTTP 409 应输出“同步正在进行、已停手”的提示: {out_a8b[-300:]!r}")
                check("同步组立即同步触发失败" not in out_a8b and "警告：TgtoDrive" not in out_a8b,
                      f"HTTP 409 不应打印触发失败警告: {out_a8b[-300:]!r}")
                check(TGTO_TOKEN not in out_a8b and TGTO_TOKEN not in err_a8b,
                      "HTTP 409 提示输出不得包含 token")
                busy_doc = json.loads((run8b / RESULT_FILENAME).read_text(encoding="utf-8"))
                check(busy_doc.get("busy") is True and busy_doc.get("status") == 409
                      and busy_doc.get("ok") is False and busy_doc.get("attempted") is True
                      and TGTO_TOKEN not in json.dumps(busy_doc, ensure_ascii=False),
                      f"HTTP 409 时 tgto_sync.json 应记录 busy/status 且无 token: {busy_doc!r}")
                summary8b = json.loads((run8b / "exec_summary.json").read_text(encoding="utf-8"))
                check(summary8b.get("errors") == [] and "执行并复核通过" in out_a8b,
                      "HTTP 409 不影响整理执行汇总")
                tgto.responder = None
                tgto.reset()

                # (9) 隐私模式：成功输出不含 token；错误里凭据被脱敏
                cfg_priv = base / "cfg_priv.json"
                _cli_cfg(cfg_priv, base, "http://127.0.0.1:9", tgto.url, tgto_sync_enabled=True)
                run9 = base / "rd_priv"
                rc_plan9, _, _, rc_a9, out_a9, err_a9 = _plan_and_apply(
                    base, cfg_priv, run9, {"/盘/待整理/ABC-130-隐私场景.mp4": 200},
                    apply_extra=["--privacy"],
                )
                check(rc_plan9 == 0 and rc_a9 == 0 and "task_id=task-abc-001" in out_a9
                      and TGTO_TOKEN not in out_a9 and TGTO_TOKEN not in err_a9,
                      f"隐私模式触发成功输出应含 task_id 且不含 token: {out_a9[-300:]!r}")
                priv_doc = json.loads((run9 / RESULT_FILENAME).read_text(encoding="utf-8"))
                check(priv_doc.get("ok") is True and TGTO_TOKEN not in json.dumps(priv_doc, ensure_ascii=False),
                      f"隐私模式 tgto_sync.json 不应含 token: {priv_doc!r}")
                tgto.reset()

                # 隐私模式 + 带凭据 URL 的失败：凭据必须脱敏
                host_port = tgto.url.split("//", 1)[1]
                cfg_cred = base / "cfg_cred.json"
                _cli_cfg(cfg_cred, base, "http://127.0.0.1:9",
                         f"http://alice:s3cretpw@{host_port}", tgto_sync_enabled=True)
                tgto.responder = lambda record: (500, f"fail {TGTO_TOKEN} http://alice:s3cretpw@{host_port}/x")
                run10 = base / "rd_cred"
                rc_plan10, _, _, rc_a10, out_a10, err_a10 = _plan_and_apply(
                    base, cfg_cred, run10, {"/盘/待整理/ABC-131-凭据场景.mp4": 100},
                    apply_extra=["--privacy"],
                )
                combined10 = out_a10 + err_a10
                check(rc_plan10 == 0 and rc_a10 == 0 and "警告" in out_a10,
                      f"隐私模式+凭据 URL 失败时整理仍成功并输出警告: rc={rc_a10}")
                check("s3cretpw" not in combined10 and "alice" not in combined10
                      and TGTO_TOKEN not in combined10,
                      f"隐私模式输出必须脱敏 URL 凭据与 token: {combined10[-300:]!r}")
                cred_doc = json.loads((run10 / RESULT_FILENAME).read_text(encoding="utf-8"))
                cred_dump = json.dumps(cred_doc, ensure_ascii=False)
                check("s3cretpw" not in cred_dump and "alice" not in cred_dump and TGTO_TOKEN not in cred_dump,
                      f"隐私模式 tgto_sync.json 不得含凭据或 token: {cred_doc!r}")
                tgto.responder = None


# ---------------- 6. organize 只触发一次 / 无新增不触发 ----------------
def _tgto_cli_organize_tests(check):
    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()
        with _EnvGuard(base / "home"):
            with _FakeTgtoServer() as tgto, FakeOpenListServer(
                files={"/盘/待整理/ABP-146-组织场景.mp4": 1000}, dirs=["/盘/已整理"],
            ) as ol:
                cfg_path = base / "cfg_org.json"
                _cli_cfg(cfg_path, base, ol.url, tgto.url, tgto_sync_enabled=True)
                rc, out, err, _ = _invoke(["organize", "--config", str(cfg_path), "--no-probe"])
                reqs = tgto.snapshot_requests()
                check(rc == 0 and "整理完成" in out,
                      f"organize 应成功: rc={rc} err={err[:300]!r}")
                check(len(reqs) == 1,
                      f"organize 有新增时只应触发一次 TgtoDrive（不得被内部 apply 重复触发）: reqs={len(reqs)}")
                check("TgtoDrive 同步组立即同步已触发：task_id=task-abc-001" in out
                      and "tgto-groups" in out,
                      f"organize 最终输出应包含触发结论: {out[-400:]!r}")
                run_dirs = [p for p in (base / "runs").iterdir() if p.is_dir()]
                check(len(run_dirs) == 1 and (run_dirs[0] / RESULT_FILENAME).exists(),
                      f"organize 运行目录应写入 tgto_sync.json: {[p.name for p in run_dirs]}")
                if run_dirs:
                    org_doc = json.loads((run_dirs[0] / RESULT_FILENAME).read_text(encoding="utf-8"))
                    check(org_doc.get("ok") is True and org_doc.get("task_id") == "task-abc-001"
                          and org_doc.get("group_id") == TGTO_GROUP_ID
                          and TGTO_TOKEN not in json.dumps(org_doc, ensure_ascii=False),
                          f"organize 的 tgto_sync.json 异常: {org_doc!r}")
                    check(TGTO_TOKEN not in (run_dirs[0] / "exec_summary.json").read_text(encoding="utf-8")
                          and TGTO_TOKEN not in (run_dirs[0] / "report.md").read_text(encoding="utf-8"),
                          "organize 报告/汇总不得写入 tgto token")
                tgto.reset()

                # organize --no-tgto-sync-strm 覆盖开启配置 → 不触发
                with FakeOpenListServer(files={"/盘/待整理/ABP-147-组织关闭.mp4": 900},
                                        dirs=["/盘/已整理"]) as ol2:
                    cfg_doc = _read_cfg_doc(cfg_path)
                    cfg_doc["base_url"] = ol2.url
                    save_config_document(cfg_path, cfg_doc)
                    rc2, out2, _, _ = _invoke(["organize", "--config", str(cfg_path), "--no-probe",
                                               "--no-tgto-sync-strm"])
                check(rc2 == 0 and "整理完成" in out2 and not tgto.snapshot_requests()
                      and "TgtoDrive" not in out2,
                      "organize --no-tgto-sync-strm 不应触发也不应输出提示")
                tgto.reset()

                # organize 无新增（仅识别失败原地保留）→ 不触发
                with FakeOpenListServer(files={"/盘/待整理/无法识别组织.mp4": 80},
                                        dirs=["/盘/已整理"]) as ol3:
                    cfg_doc = _read_cfg_doc(cfg_path)
                    cfg_doc["base_url"] = ol3.url
                    save_config_document(cfg_path, cfg_doc)
                    rc3, out3, _, _ = _invoke(["organize", "--config", str(cfg_path), "--no-probe"])
                check(rc3 == 0 and "整理完成" in out3 and not tgto.snapshot_requests()
                      and "TgtoDrive" not in out3,
                      "organize 无新增/替换时不应触发 TgtoDrive")
                new_runs = [p for p in (base / "runs").iterdir() if p.is_dir()
                            and not (p / RESULT_FILENAME).exists()]
                check(bool(new_runs), "无新增时不应生成 tgto_sync.json")


# ---------------- 7. result 文件写入边界 ----------------
def _tgto_result_file_tests(check):
    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()
        missing_dir = base / "no_such_dir"
        check(write_sync_result(missing_dir, {"ok": True}) is False,
              "运行目录不存在时 write_sync_result 应返回 False 而不抛异常")
        check(not missing_dir.exists(), "write_sync_result 不应自动创建缺失的运行目录")
        run_dir = base / "run"
        run_dir.mkdir()
        result = {"attempted": True, "ok": True, "status": 202, "task_id": "t-1",
                  "message": "ok", "group_id": TGTO_GROUP_ID, "token": TGTO_TOKEN}
        whitelist = {"attempted", "ok", "status", "busy", "task_id", "message", "group_id"}
        check(write_sync_result(run_dir, result) is True, "write_sync_result 应成功写入")
        text = (run_dir / RESULT_FILENAME).read_text(encoding="utf-8")
        doc = json.loads(text)
        check(set(doc.keys()) == whitelist and doc.get("busy") is False
              and "token" not in doc and TGTO_TOKEN not in text,
              f"tgto_sync.json 只保留白名单字段（缺省 busy=False）且绝不含 token: {doc!r}")
        busy_result = {"attempted": True, "ok": False, "status": 409, "busy": True, "task_id": "",
                       "message": "检测到 TgtoDrive 同步正在进行，本次已停手未触发（HTTP 409）",
                       "group_id": TGTO_GROUP_ID, "token": TGTO_TOKEN}
        check(write_sync_result(run_dir, busy_result) is True, "write_sync_result 应成功写入 busy=True")
        text_busy = (run_dir / RESULT_FILENAME).read_text(encoding="utf-8")
        doc_busy = json.loads(text_busy)
        check(set(doc_busy.keys()) == whitelist and doc_busy.get("busy") is True
              and doc_busy.get("status") == 409 and doc_busy.get("ok") is False
              and "token" not in doc_busy and TGTO_TOKEN not in text_busy,
              f"busy=True 的 tgto_sync.json 应保留白名单字段且不含 token: {doc_busy!r}")


# ---------------- 8. 有 errors 被跳过同步的可见性提示 ----------------
def _tgto_skip_warning_tests(check):
    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()
        with _FakeTgtoServer() as tgto:
            cfg_on = _tgto_cfg(base_url=tgto.url, token=TGTO_TOKEN, group_id=TGTO_GROUP_ID, enabled=True)
            args_on = Namespace(tgto_sync_strm=True)
            run_dir = base / "run_unit"
            run_dir.mkdir()

            def call(summary, args=args_on, cfg=cfg_on):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    cli._maybe_tgto_sync(args, cfg, summary, run_dir, privacy=False, secrets=[])
                return buf.getvalue()

            # 有 errors 且确有归档完成 → 打印跳过同步警告、不发请求、不写结果文件
            out1 = call({"errors": ["既有目标条目发生变化：LTX/A", "目标目录聚合大小不符：LTX/B"],
                         "counts": {"archive_files_done": 1, "replace_done": 0}})
            check("警告：本次存在错误（2 条），已跳过 TgtoDrive 同步" in out1
                  and "不影响整理结果，修复错误后可手动补触发" in out1,
                  f"有 errors 且有归档完成应打印跳过同步警告: {out1!r}")
            check(not tgto.snapshot_requests() and not (run_dir / RESULT_FILENAME).exists(),
                  "跳过同步警告不得发请求或写 tgto_sync.json")

            # 有 errors 且确有旧档替换完成 → 同样提示
            out2 = call({"errors": ["boom"], "counts": {"archive_files_done": 0, "replace_done": 2}})
            check("警告：本次存在错误（1 条），已跳过 TgtoDrive 同步" in out2,
                  f"有 errors 且有替换完成应打印跳过同步警告: {out2!r}")

            # 只有识别失败迁入/无归档替换完成 → 即使有 errors 也不提示
            out3 = call({"errors": ["识别失败迁入未全部完成"], "counts": {
                "archive_files_done": 0, "replace_done": 0, "failed_done": 1, "failed_total": 2}})
            check("TgtoDrive" not in out3, f"无归档/替换完成时不应提示跳过同步: {out3!r}")

            # 未开启同步开关 → 不提示
            cfg_off = _tgto_cfg(base_url=tgto.url, token=TGTO_TOKEN, group_id=TGTO_GROUP_ID, enabled=False)
            out4 = call({"errors": ["boom"], "counts": {"archive_files_done": 1}},
                        args=Namespace(tgto_sync_strm=False), cfg=cfg_off)
            check("TgtoDrive" not in out4, f"同步关闭时不应提示跳过同步: {out4!r}")

            # organize 内部 defer 调用不提示（由 organize 最终统一输出）
            args_defer = Namespace(tgto_sync_strm=True)
            args_defer._defer_tgto_sync = True
            out5 = call({"errors": ["boom"], "counts": {"archive_files_done": 1}}, args=args_defer)
            check("TgtoDrive" not in out5, f"defer 调用不应重复提示: {out5!r}")
            check(not tgto.snapshot_requests(), "跳过同步单元用例全程不应发请求")

        # CLI apply 端到端：归档成功但复核有 errors → rc=1、打印跳过同步警告、不触发同步
        with _FakeTgtoServer() as tgto, FakeOpenListServer(
            files={
                "/盘/待整理/ABC-133-错误场景.mp4": 1000,
                "/盘/已整理/其他/ABC/ABC-000/ABC-000.mp4": 500,
            },
            dirs=["/盘/已整理"],
        ) as ol:
            with _EnvGuard(base / "home"):
                cfg_path = base / "cfg_err.json"
                _cli_cfg(cfg_path, base, ol.url, tgto.url, tgto_sync_enabled=True)
                run_dir = base / "rd_err"
                rc_plan, out_plan, err_plan, _ = _invoke([
                    "plan", "--config", str(cfg_path), "--no-probe", "--run-dir", str(run_dir),
                ])
                check(rc_plan == 0, f"错误场景 plan 应成功: rc={rc_plan} err={err_plan[:200]!r}")
                # plan 之后模拟外部改动既有目标条目，使最终复核产生 errors（归档本身仍成功）
                with ol.lock:
                    ol.nodes["/盘/已整理/其他/ABC/ABC-000/ABC-000.mp4"] = 400
                rc_apply, out_apply, err_apply, _ = _invoke([
                    "apply", str(run_dir / "plan.json"), "--config", str(cfg_path), "--yes",
                ])
                check(rc_apply == 1, f"复核有 errors 时 apply 退出码应保持 1: rc={rc_apply}")
                check("警告：本次存在错误（" in out_apply and "已跳过 TgtoDrive 同步" in out_apply
                      and "不影响整理结果，修复错误后可手动补触发" in out_apply,
                      f"apply 复核错误时应显式提示跳过同步: {out_apply[-500:]!r}")
                check(not tgto.snapshot_requests() and not (run_dir / RESULT_FILENAME).exists(),
                      "复核有 errors 时不得触发 TgtoDrive 同步或写结果文件")
                summary = json.loads((run_dir / "exec_summary.json").read_text(encoding="utf-8"))
                check(bool(summary.get("errors"))
                      and summary.get("counts", {}).get("archive_files_done") == 1,
                      f"端到端应同时满足归档完成且 errors 非空: {summary.get('errors')}/{summary.get('counts')}")
