"""离线自测：隐私模式脱敏、JSON 结构与稳定性契约。"""
from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import tempfile
from pathlib import Path

from ..config import Config, ConfigError
from ..executor import PlanExecutor
from ..planner import build_plan, classify_rows
from ..scanner import (
    scan_sources,
    scan_target_parents,
)
from .support import _MockClient


def _run_privacy_mode_test(check):
    """隐私模式：开关合并、错误脱敏、视图脱敏、本地报告与执行器输出边界。"""

    from ..cli import build_parser
    from ..privacy import (
        append_exec_report,
        audit_public,
        history_public,
        prune_public,
        repair_plan_public,
        repair_summary_public,
        resolve_privacy,
        safe_error,
        status_public,
        write_plan_report,
    )
    cfg_off = Config(temp_root="/media")
    cfg_on = Config(temp_root="/media", privacy=True)
    check(resolve_privacy(cfg=cfg_on) and resolve_privacy(flag=True)
          and resolve_privacy(run_privacy=True) and not resolve_privacy(cfg=cfg_off),
          "隐私开关合并逻辑异常")
    msg = safe_error("token=TOPSECRET https://secret.example/x [429] 限流 /media/私有目录/ABC-123-标题.mp4")
    check("TOPSECRET" not in msg and "http" not in msg and "/media" not in msg
          and "标题" not in msg and "限流" in msg and "429" in msg,
          f"隐私错误脱敏不完整: {msg}")
    st = {
        "run_dir": "/Users/私人/run1", "progress_file": "/Users/私人/run1/progress.json",
        "summary_file": "/Users/私人/run1/exec_summary.json",
        "progress": {"updated_at": "t", "counts": {"a": 1}, "move_retries": 0,
                     "trash_failed": {"/media/私有目录/ABC-123-标题.mp4": "mock 错误 token=abc"}},
        "summary": {
            "finished_at": "t", "errors": ["失败 /media/私有目录/ABC-123-标题.mp4 token=abc"],
            "counts": {"archive_files_done": 1}, "failed_root": "/media/识别失败",
            "trash_numbered_videos": [{"number": "ABC-123", "size_GiB": 1.2, "reason": "x",
                                       "path": "/media/私有目录/ABC-123-标题.mp4", "done": True}],
            "failed_items": [{"path": "/media/私有目录/ABC-123-标题.mp4", "name": "ABC-123-标题.mp4",
                              "size": 1024, "reason": "r", "done": True, "verified": True}],
            "cleanup_removed_count": 0, "cleanup_failed_count": 0, "trash_numbered_video_count": 1,
            "failed_items_count": 1, "subtitle_files_done": 0, "subtitle_files_total": 0,
            "subtitle_donations_done": 0, "subtitle_donations_total": 0,
            "trash_extra_done": 0, "discarded_aux_count": 0,
            "history_record_failed": {"/media/私有目录/ABC-123-标题.mp4": "db locked token=abc"},
        },
    }
    st_pub = status_public(st)
    blob = json.dumps(st_pub, ensure_ascii=False)
    check("私有目录" not in blob and "ABC-123-标题" not in blob and "token=abc" not in blob
          and "私人" not in blob and "识别失败" not in blob and "ABC-123" in blob,
          f"status 隐私视图脱敏不完整: {blob}")
    check("failed_root" in st_pub["summary"] and st_pub["summary"]["failed_root"] == "已隐藏",
          "failed_root 应保留键并隐藏路径")
    check(isinstance(st_pub["summary"]["history_record_failed"], dict)
          and len(st_pub["summary"]["history_record_failed"]) == 1,
          f"history_record_failed 应保留 dict 形状且脱敏: {st_pub['summary'].get('history_record_failed')}")
    check(isinstance(st_pub["progress"]["trash_failed"], dict)
          and set(st_pub["progress"]["trash_failed"]) == {"#1"},
          "失败映射脱敏后应保持 dict 结构")

    hp = history_public([{
        "number": "ABC-123", "mosaic": "-LTX", "subtitle": True, "part": None,
        "size_bytes": 1024, "category": "LTX", "resolution_height": 1080, "updated_at": "t",
        "target_path": "/media/私有源/ABC-123-标题.mp4", "source_path": "/media/私有源/a.mp4",
        "spec_json": "{}",
    }], 1)
    hblob = json.dumps(hp, ensure_ascii=False)
    check("私有源" not in hblob and "ABC-123" in hblob
          and hp["history_db"] == "已隐藏"
          and hp["records"][0]["target_path"] == "已隐藏"
          and hp["records"][0]["source_path"] == "已隐藏",
          f"history 隐私视图异常: {hblob}")
    ap = audit_public({
        "ltx_root": "/media/私有根", "folder_count": 1, "total_GiB": 1,
        "min_folder_GiB": 1, "max_folder_GiB": 1, "avg_folder_GiB": 1, "threshold_bytes": 1,
        "below_threshold_count": 1, "below_threshold_GiB": 1,
        "size_buckets": {k: 0 for k in ["<1G", "1-2G", "2-3G", "3-5G", "5-10G", ">=10G"]},
        "size_buckets_GiB": {k: 0 for k in ["<1G", "1-2G", "2-3G", "3-5G", "5-10G", ">=10G"]},
        "root_files": [{"name": "私有标题.mp4", "size": 1}], "deep": False,
        "below_threshold": [{"name": "私有目录", "GiB": 1}],
    })
    check("私有" not in json.dumps(ap, ensure_ascii=False), "audit 隐私视图不应含真实名称")
    pp = prune_public({
        "dest_root": "/media/私有根", "candidate_count": 1, "candidate_GiB": 1,
        "below_GiB": 1, "below_bytes": 1,
        "candidates": [{"path": "/media/私有根/LTX/私有目录/a.mp4", "rel_path": "私有/a.mp4",
                        "name": "私有标题.mp4", "size": 1024, "subtitle_count": 1,
                        "subtitle_bytes": 10}],
        "candidates_preview": [{"name": "私有目录", "rel_path": "私有/a.mp4", "size": 1024}],
        "removed": [{"path": "/media/私有根/a.mp4", "name": "私有标题.mp4", "size": 1024,
                     "subtitle_count": 1}],
        "removed_subtitles": [{"path": "/media/私有根/a.srt", "name": "私有.srt", "size": 10}],
        "removed_folders": [{"path": "/media/私有根/私有目录", "rel_path": "私有/目录"}],
        "failed": [{"kind": "video", "path": "/media/私有根/x.mp4", "name": "私有.mp4",
                    "error": "remove /media/私有目录 token=abc"}],
        "skipped": [{"name": "私有跳过.mp4", "reason": "size_changed"}],
        "history_removed": [{"identity_key": "ABC-123||", "target_path": "/media/私有根/a.mp4",
                             "folder_rel": "私有/目录", "target_name": "私有标题.mp4"}],
        "history_backup": "/Users/私人/hist.bak.sqlite3",
        "errors": ["失败 /media/私有目录 token=abc"],
    })
    pp_blob = json.dumps(pp, ensure_ascii=False)
    check("私有" not in pp_blob and "token=abc" not in pp_blob and "ABC-123" not in pp_blob
          and pp["history_backup"] == "已隐藏" and pp["removed_folders"] == ["#1"]
          and pp["candidates"][0].get("index") == 1,
          f"prune 隐私视图异常: {pp}")
    rp = repair_plan_public({"dest_root": "/media/私有根", "holds": [{"folder_rel": "私有/TEST-1", "reason": "conflict"}]})
    check("私有" not in json.dumps(rp, ensure_ascii=False) and rp["holds"][0]["index"] == 1,
          "repair_plan 隐私视图异常")
    rs = repair_summary_public({"dest_root": "/media/私有根", "backup_path": "/Users/私人/bak.sqlite3",
                                "status": "error", "errors": [{"reason": "rename_failed", "error": "bad /media/私有"}]})
    check("私有" not in json.dumps(rs, ensure_ascii=False)
          and rs.get("backup_path") == "已隐藏" and rs.get("dest_root") == "已隐藏",
          f"repair_summary 隐私视图异常: {rs}")

    with tempfile.TemporaryDirectory() as td:
        plan = {
            "generated_at": "t", "tool_version": "test", "plan_version": 12, "privacy": True,
            "config": {"source_root": "/media/私有源", "dest_root": "/media/私有目标"},
            "failed_root": "/media/识别失败",
            "summary": {
                "total_files": 1, "total_GiB": 0.1, "archive_count": 1,
                "archive_category_counts": {"其他": 1}, "trash_count": 1,
                "trash_reasons": {"x": 1}, "hold_count": 0, "skip_count": 0,
            },
            "trash_numbered_videos": [{"number": "ABC-123", "size_GiB": 0.1, "reason": "x",
                                       "path": "/media/私有源/ABC-123-标题.mp4"}],
            "replaced_numbered_videos": [], "rows": [],
        }
        report = write_plan_report(Path(td), plan)
        text = report.read_text(encoding="utf-8")
        check("ABC-123-标题.mp4" in text and "/media/私有源" in text,
              "本机 report.md 应保留完整明细")
        summary = {
            "finished_at": "t", "duration_seconds": 1, "api_calls": 1, "move_retries": 0,
            "errors": ["失败 /media/私有源/ABC-123-标题.mp4"],
            "counts": {
                "archive_files_done": 1, "archive_files_total": 1,
                "trash_done": 100, "trash_total": 100,
                "failed_done": 252, "failed_total": 252,
            },
            "trash_numbered_videos": [{"number": "ABC-123", "size_GiB": 0.1, "reason": "x",
                                       "path": "/media/私有源/ABC-123-标题.mp4", "done": True}],
            "replaced_numbered_videos": [], "failed_items": [],
        }
        append_exec_report(Path(td), plan, summary)
        text = report.read_text(encoding="utf-8")
        check("执行结果" in text and "ABC-123-标题.mp4" in text, "执行报告应追加完整明细")
        check("归档完成：1/1" in text
              and "回收完成：100/100；识别失败迁入：252/252" in text
              and "随空目录回收的附属文件：0 个 / 0.000 GiB" in text,
              f"执行报告数值字段渲染错误: {text[-600:]}")

        # 真实执行器隐私输出：捕获 stdout，断言不含真实目录/文件名/异常原文
        cfgp = Config(
            temp_root="/media", source_root="/media/待整理", dest_root="/media/已整理",
            exclude_names=[], threshold_bytes=0, request_interval=0.1, workers=1,
            dir_settle_seconds=0.0, privacy=True,
        )
        client = _MockClient(cfgp, {"/media/待整理/私有目录/ABC-123-标题.mp4": 400})
        snap = scan_sources(client, cfgp)
        pre_rows = classify_rows(snap, 0, cfgp.to_public_dict())
        target_before = scan_target_parents(
            client, cfgp, sorted({r["parent_rel"] for r in pre_rows if r.get("parent_rel")})
        )
        plan2 = build_plan(snap, target_before, 0, {}, cfgp.to_public_dict(), rows=pre_rows, privacy=True)
        pp = Path(td) / "plan.json"
        pp.write_text(json.dumps(plan2, ensure_ascii=False), encoding="utf-8")
        ex = PlanExecutor(client, cfgp, pp, workers=1)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            summary2 = ex.run()
        ex.actions_fh.close()
        out = buf.getvalue()
        check(not summary2["errors"] and summary2.get("privacy") is True
              and "私有目录" not in out and "ABC-123-标题" not in out
              and "/media/待整理" not in out and "/media/已整理" not in out
              and "SUMMARY" in out,
              f"执行器隐私输出泄漏或未脱敏: {out[:400]}")

    # parse CLI --folder-version 与 --privacy（隔离 HOME，避免受真实用户旧版配置影响）
    from .cases_workflow import _isolated_home
    with tempfile.TemporaryDirectory() as td_parse:
        with _isolated_home(Path(td_parse)):
            ap = build_parser()
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                args = ap.parse_args(["parse", "ABC-123-U-C.mp4", "--folder-version", "流出", "--privacy", "--json"])
                args.func(args)
            parsed = json.loads(buf.getvalue())
            check(len(parsed) == 1 and parsed[0]["number"] == "ABC-123"
                  and parsed[0]["mosaic"] == "-流出" and parsed[0]["subtitle"] is True
                  and parsed[0]["source"] == "#1"
                  and parsed[0]["target_name"] == "已隐藏" and parsed[0]["folder_rel"] == "已隐藏"
                  and "ABC-123-U-C" not in buf.getvalue(),
                  f"parse 隐私/文件夹版本输出异常: {buf.getvalue()}")


def _run_token_security_test(check):
    """令牌与敏感信息防护：配置/备份权限、错误输出与 doctor --json 脱敏。"""
    import os
    import stat
    from argparse import Namespace

    from .. import cli
    from ..config import save_config_document
    from ..privacy import redact_url_credentials, scrub_secrets

    sec = "RAWSECRET-TOKEN-123456"
    msg = scrub_secrets(f"Authorization: Bearer {sec} token={sec} https://user:pass@example.com/a?x=1")
    check(sec not in msg and "user:pass" not in msg and "https://" not in msg,
          f"scrub_secrets 应隐藏 Authorization/token/URL: {msg}")
    msg2 = scrub_secrets(f'{{"token": "{sec}"}}', secrets=[sec])
    check(sec not in msg2, f"scrub_secrets 应处理 JSON 引号形式与已知令牌: {msg2}")
    msg3 = scrub_secrets("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig")
    check("eyJhbGciOiJIUzI1NiJ9" not in msg3, f"Authorization Bearer 应整体脱敏: {msg3}")
    msg4 = scrub_secrets(f"请求失败 {sec} 无键值上下文", secrets=[sec])
    check(sec not in msg4, f"已知令牌原文应被替换: {msg4}")
    cred = redact_url_credentials("http://alice:pw123@127.0.0.1:5244/base?token=t0k3n&x=1")
    check("alice" not in cred and "pw123" not in cred and "t0k3n" not in cred
          and "127.0.0.1:5244" in cred and cred.startswith("http://***@"),
          f"redact_url_credentials 应保留主机只隐藏凭据: {cred}")
    plain_url = redact_url_credentials("http://127.0.0.1:5244")
    check(plain_url == "http://127.0.0.1:5244", f"普通 URL 不应改变: {plain_url}")

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        cfg_file = base / "config.json"
        doc = {
            "base_url": "http://alice:pw123@127.0.0.1:5244", "token": sec,
            "source_root": "/盘/待整理", "dest_root": "/盘/已整理",
            "exclude_names": [], "threshold_bytes": 0, "history_db": "off", "spec_cache": "off",
            "probe_specs": False,
        }
        save_config_document(cfg_file, doc)
        if os.name == "posix":
            os.chmod(cfg_file, 0o644)  # 模拟旧配置/低权限文件，验证备份也会收紧到 0600
        save_config_document(cfg_file, doc)
        baks = sorted(base.glob("config.json.bak_*"))
        check(len(baks) == 1, f"保存配置应生成备份: {baks}")
        if os.name == "posix":
            mode_final = stat.S_IMODE(os.stat(cfg_file).st_mode)
            mode_bak = stat.S_IMODE(os.stat(baks[0]).st_mode)
            check(mode_final == 0o600, f"POSIX 配置权限应为 0600: {oct(mode_final)}")
            check(mode_bak == 0o600, f"POSIX 配置备份权限应为 0600: {oct(mode_bak)}")
        else:
            check(True, "Windows 跳过 POSIX 0600 权限断言")
            check(True, "Windows 跳过 POSIX 备份 0600 权限断言")
        leftovers = list(base.glob("*.tmp")) + list(base.glob("*.validate.tmp"))
        check(not leftovers, f"临时文件应清理: {leftovers}")

        class _BoomClient:
            def __init__(self, _cfg):
                pass

            def list_all(self, *_a, **_k):
                raise RuntimeError(
                    f"连接失败 token={sec} Authorization: Bearer {sec} "
                    "https://bob:pw456@example.com/api?token=abc"
                )

        old_client = cli.OpenListClient
        cli.OpenListClient = _BoomClient
        try:
            args = Namespace(config=str(cfg_file), profile=None, privacy=False, json=True)
            out_buf = io.StringIO()
            with contextlib.redirect_stdout(out_buf):
                rc = cli.cmd_doctor(args)
            text = out_buf.getvalue()
            check(rc == 1 and sec not in text and "pw456" not in text
                  and "example.com" not in text and "Bearer" not in text and "token=abc" not in text,
                  f"doctor --json 泄漏凭据: {text[:500]}")
            res = json.loads(text)
            check(res.get("base_url", "").startswith("http://***@") and "alice" not in res.get("base_url", ""),
                  f"doctor base_url 应隐藏 userinfo: {res.get('base_url')}")
        finally:
            cli.OpenListClient = old_client

    # main 对未捕获异常也做脱敏（非隐私模式，已知令牌来自环境变量）
    old_selftest = cli.cmd_selftest
    old_token = os.environ.get("OPENLIST_TOKEN")

    def _boom(_args):
        raise RuntimeError(f"意外失败 {sec} Authorization: Bearer {sec} https://u:p@h/x?token=zzz")

    cli.cmd_selftest = _boom
    os.environ["OPENLIST_TOKEN"] = sec
    try:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = cli.main(["selftest"])
        etext = err.getvalue()
        check(rc == 1 and sec not in etext and "u:p@" not in etext and "token=zzz" not in etext,
              f"main 非隐私异常输出泄漏凭据: {etext[:500]}")
    finally:
        cli.cmd_selftest = old_selftest
        if old_token is None:
            os.environ.pop("OPENLIST_TOKEN", None)
        else:
            os.environ["OPENLIST_TOKEN"] = old_token


def _run_stability_contracts_test(check):
    """稳定性契约：计划配置绑定、修复计划版本/历史库校验、配置环境隔离、等价路径冲突、进程锁。"""
    import os
    import subprocess
    import sys

    from ..config import (
        NAMING_MODEL,
        PLAN_VERSION,
        REPAIR_VERSION,
        save_config_document,
    )
    from ..executor import validate_plan_compatibility
    from ..locking import RunDirLock
    from ..openlist import FatalAbort
    from ..repair import execute_repair

    cfg = Config(
        temp_root="/media", source_root="/media/待整理", dest_root="/media/已整理",
        exclude_names=[], threshold_bytes=0, folder_version_rules=[],
    )
    plan = {"plan_version": PLAN_VERSION, "naming_model": NAMING_MODEL,
            "config": cfg.to_public_dict()}
    validate_plan_compatibility(plan, cfg)
    check(True, "匹配的计划配置应通过兼容性校验")

    for label, mutate in (
        ("plan_version", {"plan_version": PLAN_VERSION - 1}),
        ("naming_model", {"naming_model": "old-model"}),
        ("history_db", {"config": {**cfg.to_public_dict(), "history_db": "/tmp/other.sqlite3"}}),
        ("dest_root", {"config": {**cfg.to_public_dict(), "dest_root": "/media/另一目标"}}),
        ("folder_version_rules", {"config": {**cfg.to_public_dict(), "folder_version_rules": [
            {"folder": "某处", "version": "破解"}]}}),
    ):
        bad = json.loads(json.dumps(plan, ensure_ascii=False))
        bad.update(mutate)
        try:
            validate_plan_compatibility(bad, cfg)
            check(False, f"计划 {label} 不一致应拒绝执行")
        except FatalAbort:
            check(True, f"计划 {label} 不一致已拒绝执行")

    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        # repair：repair_version / history_db 校验；无待修复项时应正常返回 nothing_to_do
        base_repair = {
            "repair_version": REPAIR_VERSION, "dest_root": cfg.dest_root,
            "history_db": "", "holds": [], "renames": [], "counts": {},
        }
        for label, mutate in (
            ("repair_version", {"repair_version": REPAIR_VERSION + 1}),
            ("history_db", {"history_db": "/tmp/另一历史库.sqlite3"}),
            ("dest_root", {"dest_root": "/media/另一目标"}),
        ):
            bad = dict(base_repair)
            bad.update(mutate)
            try:
                execute_repair(None, cfg, bad, tdp / "repair_bad", privacy=True)
                check(False, f"repair {label} 不一致应拒绝执行")
            except FatalAbort as exc:
                check("/media/" not in str(exc) and "/tmp/" not in str(exc),
                      f"repair {label} 隐私错误文案不应含路径: {exc}")
                check(True, f"repair {label} 不一致已拒绝执行")
        noop = execute_repair(None, cfg, base_repair, tdp / "repair_noop", privacy=True)
        check(noop.get("status") == "nothing_to_do"
              and (tdp / "repair_noop" / "repair_summary.json").exists(),
              f"repair 无待修复项应返回 nothing_to_do: {noop}")

        # 等价路径冲突：绝对路径与相对路径指向同一文件夹
        try:
            Config(
                temp_root="/media", source_root="/media/待整理", dest_root="/media/已整理",
                exclude_names=[], folder_version_rules=[
                    {"folder": "/media/待整理/合集A", "version": "LTX"},
                    {"folder": "合集A", "version": "破解"},
                ],
            )
            check(False, "等价路径规则冲突应报错")
        except ConfigError:
            check(True, "等价路径规则冲突已报错")

        # 保存配置校验不读取环境变量：MDX_PRIVACY / OPENLIST_URL 不应污染文档校验结果
        cfg_file = tdp / "config.json"
        doc = {
            "base_url": "http://saved", "token": "t", "temp_root": "/media",
            "source_root": "/media/待整理", "dest_root": "/media/已整理",
            "exclude_names": [], "threshold_bytes": 0, "privacy": True,
        }
        old_env = {k: os.environ.get(k) for k in (
            "MDX_PRIVACY", "OPENLIST_URL", "OPENLIST_TOKEN", "MDX_THRESHOLD_BYTES",
        )}
        try:
            os.environ["MDX_PRIVACY"] = "0"
            os.environ["OPENLIST_URL"] = "http://env"
            os.environ["OPENLIST_TOKEN"] = "env-token"
            os.environ["MDX_THRESHOLD_BYTES"] = "123456"
            save_config_document(cfg_file, doc)
            plain = Config.load(str(cfg_file), use_env=False)
            check(plain.privacy is True and plain.base_url == "http://saved"
                  and plain.token == "t" and plain.threshold_bytes == 0,
                  f"use_env=False 不应被环境变量污染: {plain.base_url}/{plain.privacy}/{plain.threshold_bytes}")
            with_env = Config.load(str(cfg_file))
            check(with_env.privacy is False and with_env.base_url == "http://env"
                  and with_env.token == "env-token" and with_env.threshold_bytes == 123456,
                  "use_env=True 应继续应用环境变量覆盖")
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        # 进程锁：父进程持锁时子进程无法获取
        lock_dir = tdp / "lockrun"
        with RunDirLock(lock_dir, "apply.lock"):
            root = str(Path(__file__).resolve().parent.parent)
            code = (
                "import sys\n"
                f"sys.path.insert(0, {root!r})\n"
                "from mdx_ops.locking import RunDirLock\n"
                "from mdx_ops.openlist import FatalAbort\n"
                "try:\n"
                f"    RunDirLock({str(lock_dir)!r}, 'apply.lock').acquire()\n"
                "    print('ACQUIRED')\n"
                "except FatalAbort:\n"
                "    print('BLOCKED')\n"
            )
            res = subprocess.run([sys.executable, "-c", code], capture_output=True,
                                 text=True, timeout=30)
            check("BLOCKED" in (res.stdout or ""),
                  f"进程锁应阻止子进程同时获取: stdout={res.stdout!r} stderr={res.stderr[:200]!r}")
        with RunDirLock(lock_dir, "apply.lock"):
            check(True, "释放后应可重新获取进程锁")


def _flip_blob_byte(payload: bytes, index: int) -> bytes:
    data = bytearray(payload)
    data[index] ^= 0x5A
    return bytes(data)


def _reencode_with_prefix(blob: str, mutate) -> str:
    prefix, b64 = blob.split(":", 2)[0] + ":" + blob.split(":", 2)[1] + ":", blob.split(":", 2)[2]
    payload = base64.b64decode(b64)
    mutated = mutate(payload)
    return prefix + base64.b64encode(mutated).decode("ascii")


def _run_secret_store_test(check):
    """protect_secret/unprotect_secret：本地密钥认证加密往返、篡改/错密钥拒绝、DPAPI 往返。"""
    from ..secret_store import (
        DPAPI_PREFIX,
        LOCAL_PREFIX,
        SecretStoreError,
        protect_secret,
        unprotect_secret,
    )

    secret = "TEST-SECRET-TOKEN-1234567890-中文"
    with tempfile.TemporaryDirectory() as td:
        key_path = Path(td) / "nested" / "secret.key"
        blob = protect_secret(secret, backend="local", key_path=key_path)
        check(blob.startswith(LOCAL_PREFIX), f"local 密文应带 local:v1: 前缀: {blob[:20]}")
        check(key_path.exists() and len(key_path.read_bytes()) == 32,
              f"local 密钥文件应为 32 字节: {key_path}")
        if os.name == "posix":
            mode = os.stat(key_path).st_mode & 0o777
            check(mode == 0o600, f"local 密钥文件创建权限应为 0600: {oct(mode)}")
            os.chmod(key_path, 0o644)
            protect_secret(secret, backend="local", key_path=key_path)
            mode2 = os.stat(key_path).st_mode & 0o777
            check(mode2 == 0o600, f"已存在密钥文件应自动收紧为 0600: {oct(mode2)}")
        else:
            check(True, "Windows 跳过 POSIX 密钥文件权限创建断言")
            check(True, "Windows 跳过 POSIX 密钥文件权限收紧断言")
        check(unprotect_secret(blob, key_path=key_path) == secret,
              "local 认证加密往返应还原原文")
        check(unprotect_secret(protect_secret("", backend="local", key_path=key_path),
                               key_path=key_path) == "",
              "local 认证加密应支持空字符串往返")
        blob2 = protect_secret(secret, backend="local", key_path=key_path)
        check(blob != blob2, "local 加密每次应使用随机 nonce")

        # 密文（ct）篡改、标签（tag）篡改、截断、错误密钥、缺失密钥、格式错误均应拒绝
        cases = [
            ("密文篡改", _reencode_with_prefix(blob, lambda b: _flip_blob_byte(b, len(b) - 1))),
            ("标签篡改", _reencode_with_prefix(blob, lambda b: _flip_blob_byte(b, 16))),
            ("截断", LOCAL_PREFIX + base64.b64encode(base64.b64decode(blob[len(LOCAL_PREFIX):])[:20]).decode("ascii")),
            ("非法 base64", LOCAL_PREFIX + "!!!not-base64!!!"),
            ("未知前缀", "plain:v1:" + blob[len(LOCAL_PREFIX):]),
        ]
        for label, bad_blob in cases:
            try:
                unprotect_secret(bad_blob, key_path=key_path)
                check(False, f"local {label} 应被拒绝")
            except SecretStoreError as exc:
                msg = str(exc)
                check(secret not in msg and bad_blob not in msg and "config-init" in msg and "OPENLIST_TOKEN" in msg,
                      f"local {label} 错误信息应友好且不含密文/明文: {msg}")

        other_key = Path(td) / "other.key"
        other_key.write_bytes(os.urandom(32))
        try:
            unprotect_secret(blob, key_path=other_key)
            check(False, "local 错误密钥应拒绝解密")
        except SecretStoreError as exc:
            check(secret not in str(exc) and "config-init" in str(exc), f"错误密钥提示异常: {exc}")

        missing_key = Path(td) / "missing.key"
        try:
            unprotect_secret(blob, key_path=missing_key)
            check(False, "local 缺失密钥应拒绝解密")
        except SecretStoreError as exc:
            check("密文校验失败" not in str(exc) and "密钥" in str(exc)
                  and "OPENLIST_TOKEN" in str(exc), f"缺失密钥提示异常: {exc}")

        broken_key = Path(td) / "broken.key"
        broken_key.write_bytes(b"short")
        try:
            protect_secret(secret, backend="local", key_path=broken_key)
            check(False, "local 损坏密钥文件应报错")
        except SecretStoreError as exc:
            check(len(str(exc)) < 200, f"损坏密钥错误信息应简洁: {exc}")

    if os.name == "nt":
        dp = protect_secret(secret)
        check(dp.startswith(DPAPI_PREFIX), f"Windows 默认密文应带 dpapi:v1: 前缀: {dp[:20]}")
        check(unprotect_secret(dp) == secret, "DPAPI 往返应还原原文")
        tampered = _reencode_with_prefix(dp, lambda b: _flip_blob_byte(b, len(b) // 2))
        try:
            unprotect_secret(tampered)
            check(False, "DPAPI 密文篡改应拒绝解密")
        except SecretStoreError as exc:
            check(secret not in str(exc) and tampered not in str(exc)
                  and "config-init" in str(exc) and "OPENLIST_TOKEN" in str(exc),
                  f"DPAPI 篡改错误信息应友好且不含密文/明文: {exc}")
    else:
        check(True, "非 Windows 跳过 DPAPI 前缀断言")
        check(True, "非 Windows 跳过 DPAPI 往返断言")
        check(True, "非 Windows 跳过 DPAPI 篡改断言")


def _run_config_encryption_test(check):
    """配置加密落盘：无明文、含 token_enc/config_version、备份不含明文、旧格式读入与保存升级。"""
    from argparse import Namespace

    from .. import cli
    from ..config import (
        CONFIG_SCHEMA_VERSION,
        Config,
        ConfigError,
        default_config_path,
        resolve_config_path,
        save_config_document,
    )
    from .cases_workflow import _isolated_home

    top_secret = "TOP-PLAINTEXT-TOKEN-AAAA1111"
    prof_secret = "PROFILE-PLAINTEXT-TOKEN-BBBB2222"
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        home = base / "home"
        home.mkdir()
        with _isolated_home(home):
            cfg_file = base / "config.json"
            doc = {
                "base_url": "http://127.0.0.1:5244", "token": top_secret,
                "source_root": "/盘/待整理", "dest_root": "/盘/已整理",
                "failed_root": "", "history_db": "off", "spec_cache": "off",
                "probe_specs": False, "exclude_names": [], "threshold_bytes": 0,
                "profiles": {
                    "bt": {"token": prof_secret, "dest_root": "/盘/已整理bt"},
                },
            }
            save_config_document(cfg_file, doc)
            raw_text = cfg_file.read_text(encoding="utf-8")
            raw = json.loads(raw_text)
            check(top_secret not in raw_text and prof_secret not in raw_text,
                  "保存后的配置不应含明文 token")
            check('"token"' not in raw_text, "保存后的配置不应保留明文 token 字段")
            check(raw.get("config_version") == CONFIG_SCHEMA_VERSION
                  and isinstance(raw.get("token_enc"), str) and raw["token_enc"],
                  f"保存后的配置应写 config_version 与 token_enc: {list(raw.keys())}")
            prof_raw = (raw.get("profiles") or {}).get("bt") or {}
            check(isinstance(prof_raw.get("token_enc"), str) and "token" not in prof_raw,
                  "profiles 下的明文 token 也应加密为 token_enc")
            check(Config.load(str(cfg_file), use_env=False).token == top_secret,
                  "Config.load 应能解密还原顶层 token")
            check(Config.load(str(cfg_file), profile="bt", use_env=False).token == prof_secret,
                  "Config.load 应能解密还原 profile token")
            if os.name == "posix":
                key_file = home / ".config" / "mdx-tool" / "secret.key"
                check(key_file.exists() and (os.stat(key_file).st_mode & 0o777) == 0o600,
                      f"POSIX 本地密钥文件应在隔离 HOME 下创建且 0600: {key_file}")
            else:
                check(True, "Windows 使用 DPAPI，无本地密钥文件断言")

            # OPENLIST_TOKEN 环境变量优先于配置文件中的加密令牌
            old_env = os.environ.get("OPENLIST_TOKEN")
            os.environ["OPENLIST_TOKEN"] = "ENV-OVERRIDE-TOKEN-CCCC3333"
            try:
                check(Config.load(str(cfg_file)).token == "ENV-OVERRIDE-TOKEN-CCCC3333",
                      "OPENLIST_TOKEN 环境变量应优先于 token_enc")
                check(Config.load(str(cfg_file), use_env=False).token == top_secret,
                      "use_env=False 时应忽略 OPENLIST_TOKEN 并回退到 token_enc")
            finally:
                if old_env is None:
                    os.environ.pop("OPENLIST_TOKEN", None)
                else:
                    os.environ["OPENLIST_TOKEN"] = old_env

            # 已有 token_enc 保持不变，即使内存中同时带明文 token 也不会覆盖
            before_enc = raw["token_enc"]
            doc_keep = json.loads(raw_text)
            doc_keep["token"] = "SHOULD-BE-IGNORED-DDDD4444"
            save_config_document(cfg_file, doc_keep)
            raw_keep = json.loads(cfg_file.read_text(encoding="utf-8"))
            check(raw_keep.get("token_enc") == before_enc
                  and Config.load(str(cfg_file), use_env=False).token == top_secret
                  and '"token"' not in cfg_file.read_text(encoding="utf-8"),
                  "已有 token_enc 应保持不变且不写回明文 token")

            # 连续保存：所有生成备份均不含明文 token
            second_secret = "SECOND-PLAINTEXT-TOKEN-EEEE5555"
            doc2 = json.loads(json.dumps(doc))
            doc2["token"] = second_secret
            doc2.pop("profiles", None)
            save_config_document(cfg_file, doc2)
            save_config_document(cfg_file, doc2)
            baks = sorted(base.glob("config.json.bak_*"))
            check(len(baks) == 3, f"连续保存应累计生成 3 个备份: {[b.name for b in baks]}")
            for bp in baks:
                text = bp.read_text(encoding="utf-8")
                bak = json.loads(text)
                check(top_secret not in text and prof_secret not in text and second_secret not in text
                      and '"token"' not in text and "token_enc" in bak
                      and bak.get("config_version") == CONFIG_SCHEMA_VERSION,
                      f"备份 {bp.name} 应为加密版本且不含明文 token")
                if os.name == "posix":
                    check((os.stat(bp).st_mode & 0o777) == 0o600,
                          f"POSIX 备份权限应为 0600: {bp.name}")
                else:
                    check(True, "Windows 跳过 POSIX 备份权限断言")

            # 命令读 raw 再回写（privacy / folder-rule）：保留密文令牌且不写回明文
            raw_before = json.loads(cfg_file.read_text(encoding="utf-8"))
            enc_before = raw_before["token_enc"]
            with contextlib.redirect_stdout(io.StringIO()):
                cli.cmd_privacy(Namespace(config=str(cfg_file), profile=None, state="on"))
            raw_after = json.loads(cfg_file.read_text(encoding="utf-8"))
            check(raw_after.get("token_enc") == enc_before and "token" not in raw_after
                  and raw_after.get("privacy") is True
                  and Config.load(str(cfg_file), use_env=False).token == second_secret,
                  "privacy 回写应保留 token_enc 且不丢失令牌")
            with contextlib.redirect_stdout(io.StringIO()):
                cli.cmd_folder_rule(Namespace(config=str(cfg_file), profile=None, privacy=False,
                                              folder_rule_cmd="add", folder="合集A", version="破解"))
            raw_rule = json.loads(cfg_file.read_text(encoding="utf-8"))
            check(raw_rule.get("token_enc") == enc_before and "token" not in raw_rule
                  and Config.load(str(cfg_file), use_env=False).token == second_secret,
                  "folder-rule add 回写应保留 token_enc 且不丢失令牌")
            with contextlib.redirect_stdout(io.StringIO()):
                cli.cmd_folder_rule(Namespace(config=str(cfg_file), profile=None, privacy=False,
                                              folder_rule_cmd="remove", folder="合集A"))
            raw_rule2 = json.loads(cfg_file.read_text(encoding="utf-8"))
            check(raw_rule2.get("token_enc") == enc_before and "token" not in raw_rule2
                  and Config.load(str(cfg_file), use_env=False).token == second_secret,
                  "folder-rule remove 回写应保留 token_enc 且不丢失令牌")

            # 旧格式（明文 token、无 config_version）可读；经一次保存后自动升级为加密格式
            old_file = base / "old_config.json"
            old_doc = {
                "base_url": "http://127.0.0.1:5244", "token": "OLD-FORMAT-PLAINTEXT-FFFF6666",
                "source_root": "/盘/待整理", "dest_root": "/盘/已整理", "failed_root": "",
                "history_db": "off", "spec_cache": "off", "probe_specs": False,
            }
            old_file.write_text(json.dumps(old_doc, ensure_ascii=False, indent=2), encoding="utf-8")
            old_cfg = Config.load(str(old_file), use_env=False)
            check(old_cfg.token == "OLD-FORMAT-PLAINTEXT-FFFF6666",
                  "旧格式明文 token 应可读入（仅兼容读取）")
            with contextlib.redirect_stdout(io.StringIO()):
                cli.cmd_privacy(Namespace(config=str(old_file), profile=None, state="on"))
            updated_text = old_file.read_text(encoding="utf-8")
            updated = json.loads(updated_text)
            check("OLD-FORMAT-PLAINTEXT-FFFF6666" not in updated_text
                  and '"token"' not in updated_text
                  and "token_enc" in updated and updated.get("config_version") == CONFIG_SCHEMA_VERSION,
                  "旧格式经一次保存后应自动升级为加密格式")
            check(Config.load(str(old_file), use_env=False).token == "OLD-FORMAT-PLAINTEXT-FFFF6666",
                  "升级后的配置应能还原原 token")
            old_baks = sorted(base.glob("old_config.json.bak_*"))
            check(len(old_baks) == 1
                  and "OLD-FORMAT-PLAINTEXT-FFFF6666" not in old_baks[0].read_text(encoding="utf-8")
                  and "token_enc" in old_baks[0].read_text(encoding="utf-8"),
                  "旧格式配置被覆盖时备份也必须写成加密转换后的版本")
            check(Config.load(str(old_baks[0]), use_env=False).token == "OLD-FORMAT-PLAINTEXT-FFFF6666",
                  "旧格式加密备份应仍可还原原 token")

            # 解密失败：密文损坏时抛清晰错误，错误信息不含密文/明文
            broken_file = base / "broken_config.json"
            broken_doc = json.loads(cfg_file.read_text(encoding="utf-8"))
            token_enc = broken_doc["token_enc"]
            broken_doc["token_enc"] = _reencode_with_prefix(
                token_enc, lambda b: _flip_blob_byte(b, len(b) - 1)
            )
            broken_file.write_text(json.dumps(broken_doc, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                Config.load(str(broken_file), use_env=False)
                check(False, "密文损坏时 Config.load 应报错")
            except ConfigError as exc:
                msg = str(exc)
                check(second_secret not in msg and broken_doc["token_enc"] not in msg
                      and "config-init" in msg and "OPENLIST_TOKEN" in msg,
                      f"解密失败报错应友好且不含密文/明文: {msg}")

            # resolve_config_path 简化为显式优先否则默认路径，不探测旧版 fh-tool/ltx-tool 目录
            legacy = home / ".config" / "ltx-tool" / "config.json"
            legacy.parent.mkdir(parents=True, exist_ok=True)
            legacy.write_text('{"token": "LEGACY"}', encoding="utf-8")
            check(default_config_path() == home / ".config" / "mdx-tool" / "config.json"
                  and resolve_config_path() == default_config_path(),
                  "默认配置路径应固定为 ~/.config/mdx-tool/config.json，不探测旧版目录")
            check(resolve_config_path(str(legacy)) == legacy,
                  "显式 --config 仍应优先")


def _run_config_init_encryption_test(check):
    """config-init 端到端：隔离 HOME/output，落盘不含明文 token，Config.load 可取回，环境变量优先。"""
    from argparse import Namespace

    from .. import cli
    from ..config import CONFIG_SCHEMA_VERSION, Config, resolve_config_path
    from .cases_workflow import _isolated_home, _non_tty_stdin

    init_secret = "INIT-E2E-PLAINTEXT-TOKEN-GGGG7777"
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        home = base / "home"
        home.mkdir()
        out_file = base / "out" / "config.json"
        with _isolated_home(home):
            init_args = Namespace(
                output=str(out_file), base_url="http://127.0.0.1:5244", token=init_secret,
                source_root="/盘/新待整理", dest_root="/盘/新已整理", failed_root="",
                history_db="off", spec_cache="off", ffprobe_path="auto",
                report_retention=0, force=False, confirm_change=None, history_mode=None,
            )
            out = io.StringIO()
            with _non_tty_stdin(), contextlib.redirect_stdout(out):
                rc = cli.cmd_config_init(init_args)
            text = out_file.read_text(encoding="utf-8")
            raw = json.loads(text)
            check(rc == 0 and out_file.exists(), f"config-init 应生成配置文件: rc={rc} out={out.getvalue()[:200]}")
            check(init_secret not in text and '"token"' not in text and "token_enc" in raw
                  and raw.get("config_version") == CONFIG_SCHEMA_VERSION,
                  "config-init 落盘配置应为加密格式且无明文 token")
            check(Config.load(str(out_file), use_env=False).token == init_secret,
                  "config-init 后 Config.load 应能取回原始令牌")
            old_env = os.environ.get("OPENLIST_TOKEN")
            os.environ["OPENLIST_TOKEN"] = "INIT-ENV-OVERRIDE-HHHH8888"
            try:
                check(Config.load(str(out_file)).token == "INIT-ENV-OVERRIDE-HHHH8888",
                      "config-init 生成的配置仍应以 OPENLIST_TOKEN 环境变量优先")
            finally:
                if old_env is None:
                    os.environ.pop("OPENLIST_TOKEN", None)
                else:
                    os.environ["OPENLIST_TOKEN"] = old_env
            check(resolve_config_path() == home / ".config" / "mdx-tool" / "config.json",
                  "config-init 测试未污染真实默认配置路径")
            if os.name == "posix":
                key_file = home / ".config" / "mdx-tool" / "secret.key"
                check(key_file.exists() and len(key_file.read_bytes()) == 32
                      and (os.stat(key_file).st_mode & 0o777) == 0o600,
                      f"POSIX config-init 应在隔离 HOME 生成 0600 本地密钥: {key_file}")
            else:
                check(True, "Windows 使用 DPAPI，无本地密钥文件断言")


def _run_exec_report_consistency_test(check):
    """report.md 执行结果数值与同源 exec_summary 一致（归档/回收/失败迁入非零且逐项匹配）。"""
    from ..privacy import append_exec_report

    cfg = Config(
        temp_root="/media", source_root="/media/待整理", dest_root="/media/已整理",
        failed_root="/media/识别失败", exclude_names=[], threshold_bytes=0,
        request_interval=0.1, workers=1, dir_settle_seconds=0.0,
    )
    files = {
        "/media/待整理/ABP-146.mp4": 600,
        "/media/待整理/www@ABP-146.mp4": 500,
        "/media/待整理/无法识别视频.mp4": 120,
    }
    client = _MockClient(cfg, files)
    snap = scan_sources(client, cfg)
    pre_rows = classify_rows(snap, cfg.threshold_bytes, cfg.to_public_dict())
    parent_rels = sorted({r["parent_rel"] for r in pre_rows if r.get("parent_rel")})
    target_before = scan_target_parents(client, cfg, parent_rels)
    plan = build_plan(snap, target_before, cfg.threshold_bytes, {}, cfg.to_public_dict())
    with tempfile.TemporaryDirectory() as td:
        run_dir = Path(td)
        plan_path = run_dir / "plan.json"
        plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        ex = PlanExecutor(client, cfg, plan_path, workers=1)
        try:
            summary = ex.run()
        finally:
            ex.actions_fh.close()
        counts = summary.get("counts") or {}
        check(not summary.get("errors")
              and counts.get("archive_files_done") == 1 and counts.get("archive_files_total") == 1
              and counts.get("trash_done") == 1 and counts.get("trash_total") == 1
              and counts.get("failed_done") == 1 and counts.get("failed_total") == 1,
              f"同源 summary 计数异常: errors={summary.get('errors')} counts={counts}")
        report = append_exec_report(run_dir, plan, summary)
        text = report.read_text(encoding="utf-8")
        archive_line = f"归档完成：{counts.get('archive_files_done')}/{counts.get('archive_files_total')}"
        recycle_line = (
            f"回收完成：{counts.get('trash_done')}/{counts.get('trash_total')}；"
            f"识别失败迁入：{counts.get('failed_done')}/{counts.get('failed_total')}"
        )
        check(archive_line in text and recycle_line in text
              and "归档完成：0/0" not in text and "回收完成：0/0" not in text
              and "识别失败迁入：0/0" not in text,
              f"report.md 数值应与 exec_summary 一致且非 0/0: {text[-500:]}")
        check("随空目录回收的附属文件：0 个 / 0.000 GiB" in text,
              f"无附属文件时报告应显示 0 个 / 0.000 GiB: {text[-500:]}")
