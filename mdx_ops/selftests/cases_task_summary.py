"""离线自测：任务总结报告（终端块固定格式、summary.json/md 落盘、异常/隐私/脱敏兜底）。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
from pathlib import Path

from .. import __version__, cli, task_summary
from .cli_support import IsolatedHome as _EnvGuard
from .cli_support import invoke_cli as _invoke
from .cli_support import write_test_config
from .fake_openlist import FakeOpenListServer

TOKEN = "TASK_SUMMARY_SECRET_TOKEN_9x3"
HEADER = "==================== 任务总结报告 ===================="
FOOTER = "=" * 52


def _write_cfg(path: Path, base: Path, url: str, **overrides) -> None:
    write_test_config(path, base, url, TOKEN, **overrides)


def _block_of(out: str) -> str:
    idx = out.rfind(HEADER)
    return out[idx:] if idx >= 0 else ""


def _block_lines(out: str) -> list[str]:
    block = _block_of(out).rstrip("\n")
    return block.splitlines()


def _block_line(out: str, prefix: str) -> str:
    for line in _block_lines(out):
        if line.startswith(prefix):
            return line
    return ""


def _run_plan_and_apply_blocks_test(check):
    with tempfile.TemporaryDirectory() as td, _EnvGuard(Path(td) / "home"):
        base = Path(td).resolve()
        files = {"/盘/待整理/ABC-123-摘要测试.mp4": 1000, "/盘/待整理/坏名字.mp4": 100}
        with FakeOpenListServer(files=files, dirs=["/盘/已整理"]) as srv:
            cfg = base / "config.json"
            _write_cfg(cfg, base, srv.url)

            # a) plan --json：stdout 仍是纯 JSON、无总结块，但 run_dir 下 summary.json/md 正常落盘
            run_json = base / "rd_json"
            rc, out, err, _ = _invoke([
                "plan", "--config", str(cfg), "--no-probe", "--run-dir", str(run_json), "--json",
            ])
            doc = {}
            try:
                # plan --json 既有行为会先打印进度行，最后输出 JSON 摘要；总结块不得追加在其后
                json_start = out.find("{")
                doc = json.loads(out[json_start:]) if json_start >= 0 else {}
            except Exception:
                doc = {}
            check(rc == 0 and doc.get("summary") and "任务总结报告" not in out
                  and out.rstrip("\n").endswith("}"),
                  f"plan --json 末尾应保持 JSON 且无总结块: rc={rc} out={out[:300]!r} err={err[:200]!r}")
            sj = run_json / "summary.json"
            sm = run_json / "summary.md"
            sdoc = json.loads(sj.read_text(encoding="utf-8")) if sj.exists() else {}
            labels = [m.get("label") for m in (sdoc.get("metrics") or [])]
            check(sj.exists() and sm.exists() and sdoc.get("schema") == "mdx-task-summary-v1"
                  and sdoc.get("command") == "plan" and sdoc.get("status") == "success"
                  and sdoc.get("exit_code") == 0 and sdoc.get("privacy") is False
                  and sdoc.get("tool_version") == __version__
                  and sdoc.get("run_dir") == str(run_json.resolve())
                  and sdoc.get("report_path") == str(run_json.resolve() / "report.md")
                  and (sdoc.get("summary_files") or {}).get("json") == str(sj.resolve())
                  and (sdoc.get("summary_files") or {}).get("md") == str(sm.resolve()),
                  f"plan --json 应落盘 summary.json/md: {sdoc}")
            check(labels == ["文件总数", "待归档", "待回收", "广告小视频剔除", "低阈值剔除", "识别失败", "更优替换", "人工复核", "跳过"],
                  f"plan 指标标签/顺序异常: {labels}")
            check(all(("/盘" not in str(m.get("value")) and "ABC-123" not in str(m.get("value")))
                      for m in (sdoc.get("metrics") or [])),
                  f"plan 指标不得包含文件名/路径: {sdoc.get('metrics')}")

            # b) plan 非 --json：stdout 末尾为固定总结块
            run_txt = base / "rd_text"
            rc, out, err, _ = _invoke([
                "plan", "--config", str(cfg), "--no-probe", "--run-dir", str(run_txt),
            ])
            lines = out.rstrip("\n").splitlines()
            check(rc == 0 and lines and lines[-1] == FOOTER and lines[-2] == "备注：无"
                  and ("\n" + HEADER + "\n") in out,
                  f"plan 文本输出末尾应为总结块: tail={out[-260:]!r}")
            check("任务：plan（只读计划（预览））" in out and "结果：成功（退出码 0）" in out
                  and "  - 文件总数：" in out and "  - 待归档：" in out
                  and ("摘要：" + str(run_txt.resolve() / "summary.md")) in out
                  and ("运行目录：" + str(run_txt.resolve())) in out
                  and ("报告：" + str(run_txt.resolve() / "report.md")) in out,
                  f"plan 总结块字段异常: {out[-500:]!r}")
            md_text = (run_txt / "summary.md").read_text(encoding="utf-8")
            check(md_text.startswith("# 任务总结报告") and "任务：plan（只读计划（预览））" in md_text
                  and "- 文件总数：" in md_text and "工具版本：" in md_text,
                  f"summary.md 内容异常: {md_text[:400]!r}")

            # d) apply 无 --yes：仅预览，不写执行产物，记预览指标与备注
            plan_path = run_txt / "plan.json"
            srv.reset_requests()
            rc, out, err, _ = _invoke(["apply", str(plan_path), "--config", str(cfg)])
            blk = _block_of(out)
            check(rc == 2 and "备注：仅预览，未执行写操作；确认后加 --yes 执行" in blk
                  and "  - 待归档：" in blk and "  - 待回收：" in blk
                  and "结果：成功（退出码 2）" in blk,
                  f"apply 预览总结块异常: rc={rc} block={blk!r} err={err[:200]!r}")
            check(not srv.write_requests() and not (run_txt / "progress.json").exists()
                  and not (run_txt / "exec_summary.json").exists(),
                  "apply 预览不得执行写操作或写进度/汇总")
            prev_doc = json.loads((run_txt / "summary.json").read_text(encoding="utf-8"))
            prev_labels = [m.get("label") for m in (prev_doc.get("metrics") or [])]
            check(prev_doc.get("status") == "success" and prev_doc.get("exit_code") == 2
                  and prev_labels == ["待归档", "待回收", "广告小视频剔除", "迁入识别失败", "人工复核", "跳过"]
                  and "仅预览，未执行写操作；确认后加 --yes 执行" in (prev_doc.get("notes") or []),
                  f"apply 预览 summary 异常: {prev_doc}")

        # c) organize 成功（mock 回环服务）：块含 归档完成/错误数，run_dir 同时有 report.md 与 summary.json
        with FakeOpenListServer(files={"/盘/待整理/ABC-456-组织测试.mp4": 1000},
                                dirs=["/盘/已整理"]) as srv:
            cfg = base / "cfg_org.json"
            _write_cfg(cfg, base, srv.url)
            rc, out, err, _ = _invoke(["organize", "--config", str(cfg), "--no-probe"])
            blk = _block_of(out)
            check(rc == 0 and "结果：成功（退出码 0）" in blk and "  - 归档完成：" in blk
                  and "  - 错误数：0" in blk and "  - 同步钩子：未启用" in blk,
                  f"organize 总结块异常: rc={rc} err={err[:200]!r} block={blk[:500]!r}")
            run_dirs = [p for p in (base / "runs").iterdir() if p.is_dir() and p.name != "_summaries"]
            check(len(run_dirs) == 1, f"organize 应生成 1 个运行目录: {[p.name for p in run_dirs]}")
            if run_dirs:
                rdir = run_dirs[0]
                sdoc = json.loads((rdir / "summary.json").read_text(encoding="utf-8"))
                org_labels = [m.get("label") for m in (sdoc.get("metrics") or [])]
                check((rdir / "report.md").exists() and (rdir / "summary.md").exists()
                      and sdoc.get("schema") == "mdx-task-summary-v1"
                      and sdoc.get("command") == "organize" and sdoc.get("status") == "success"
                      and sdoc.get("exit_code") == 0
                      and (sdoc.get("summary_files") or {}).get("json") == str((rdir / "summary.json").resolve())
                      and "归档完成" in org_labels and "回收完成" in org_labels
                      and "识别失败迁入" in org_labels and "错误数" in org_labels
                      and "警告数" in org_labels,
                      f"organize run_dir 摘要异常: {sdoc}")
        task_summary.reset()


def _run_exception_paths_test(check):
    # e/f/i：配置错误、配置错误+合法 runs_dir 回退、业务失败（doctor/历史库重建 FatalAbort）
    with tempfile.TemporaryDirectory() as td, _EnvGuard(Path(td) / "home"):
        base = Path(td).resolve()
        # f) 缺配置：ConfigError → 退出码 2、块含错误与 摘要：未生成
        rc, out, err, _ = _invoke(["doctor", "--config", str(base / "missing.json")])
        check(rc == 2 and "任务总结报告" in out and "结果：配置错误（退出码 2）" in out
              and "失败阶段：" in out and "错误：" in out and "摘要：未生成" in out
              and not (base / "runs").exists(),
              f"缺配置总结块异常: rc={rc} out={out[-400:]!r} err={err[:200]!r}")

        # f) 坏配置含令牌且错误文本会回显该令牌：终端与块错误行必须脱敏
        leak = "LEAK_SECRET_TOKEN_7q9"
        bad = base / "bad_secret.json"
        bad.write_text(json.dumps({
            "config_version": leak, "base_url": "http://127.0.0.1:9", "token": leak,
            "source_root": "/盘/待整理", "dest_root": "/盘/已整理",
        }, ensure_ascii=False), encoding="utf-8")
        rc, out, err, _ = _invoke(["doctor", "--config", str(bad)])
        check(rc == 2 and "结果：配置错误（退出码 2）" in out and "错误：" in out
              and "摘要：未生成" in out and leak not in out + err and "***" in out
              and "config_version" in out,
              f"配置错误含令牌应脱敏且不写摘要: rc={rc} out={out[-400:]!r} err={err[:300]!r}")

        # f/i) 配置损坏但原始文档带显式 runs_dir：Config.load 失败后按原始文档回退写入 _summaries
        fb_runs = base / "runs_fallback"
        fb_cfg = base / "bad_with_runs.json"
        fb_cfg.write_text(json.dumps({
            "base_url": "http://127.0.0.1:9", "token": TOKEN,
            "runs_dir": str(fb_runs),
            # 故意缺少 source_root/dest_root，触发 ConfigError
        }, ensure_ascii=False), encoding="utf-8")
        rc, out, err, _ = _invoke(["doctor", "--config", str(fb_cfg)])
        fb_files = sorted((fb_runs / "_summaries").glob("*_doctor.json"))
        fb_doc = json.loads(fb_files[0].read_text(encoding="utf-8")) if fb_files else {}
        check(rc == 2 and len(fb_files) == 1 and fb_doc.get("schema") == "mdx-task-summary-v1"
              and fb_doc.get("status") == "config_error" and fb_doc.get("exit_code") == 2
              and fb_doc.get("failed_stage") and fb_doc.get("error")
              and TOKEN not in json.dumps(fb_doc, ensure_ascii=False)
              and "结果：配置错误（退出码 2）" in out,
              f"配置失败应按原始文档 runs_dir 写摘要: rc={rc} files={fb_files} doc={fb_doc} out={out[-300:]!r}")

        # e) doctor --json：纯 JSON 无块 + _summaries 生成，连续两次不同名
        with FakeOpenListServer(files={"/盘/待整理/a.mp4": 10}, dirs=["/盘/已整理"]) as srv:
            cfg = base / "cfg_doc.json"
            _write_cfg(cfg, base, srv.url)
            rc1, out1, err1, _ = _invoke(["doctor", "--config", str(cfg), "--json"])
            try:
                d1 = json.loads(out1)
            except Exception:
                d1 = {}
            rc2, out2, err2, _ = _invoke(["doctor", "--config", str(cfg), "--json"])
            try:
                d2 = json.loads(out2)
            except Exception:
                d2 = {}
            check(rc1 == 0 and rc2 == 0 and d1.get("ok") is True and d2.get("ok") is True
                  and "任务总结报告" not in out1 and "任务总结报告" not in out2,
                  f"doctor --json 应保持纯 JSON 无总结块: rc={rc1}/{rc2} err={err1[:200]!r}")
            sdir = base / "runs" / "_summaries"
            jsons = sorted(sdir.glob("*_doctor*.json"))
            mds = sorted(sdir.glob("*_doctor*.md"))
            check(len(jsons) == 2 and len(mds) == 2 and jsons[0].name != jsons[1].name,
                  f"doctor 连续两次应生成两个不同摘要文件: {[p.name for p in jsons]}")
            if jsons:
                ddoc = json.loads(jsons[-1].read_text(encoding="utf-8"))
                labels = [m.get("label") for m in (ddoc.get("metrics") or [])]
                files_meta = ddoc.get("summary_files") or {}
                check(ddoc.get("command") == "doctor" and ddoc.get("status") == "success"
                      and labels == ["检查项总数", "通过", "未通过（非关键）", "失败（关键）"]
                      and files_meta.get("json") == str(jsons[-1].resolve())
                      and files_meta.get("md") == str(jsons[-1].with_suffix(".md").resolve())
                      and jsons[-1].with_suffix(".md").exists(),
                      f"doctor 摘要文件内容异常: {ddoc}")

        # _unique_summary_path 重名后缀逻辑直接单测
        with tempfile.TemporaryDirectory() as td2:
            d = Path(td2)
            p0 = task_summary._unique_summary_path(d, "20261226_000000_doctor", ".json")
            check(p0.name == "20261226_000000_doctor.json", f"唯一摘要名首项异常: {p0.name}")
            (d / "20261226_000000_doctor.md").write_text("x", encoding="utf-8")
            p1 = task_summary._unique_summary_path(d, "20261226_000000_doctor", ".json")
            check(p1.name == "20261226_000000_doctor_1.json", f"同名 md 存在时应追加 _1: {p1.name}")
            p2 = p1.with_suffix(".md")
            p1.write_text("{}", encoding="utf-8")
            p2.write_text("x", encoding="utf-8")
            p3 = task_summary._unique_summary_path(d, "20261226_000000_doctor", ".json")
            check(p3.name == "20261226_000000_doctor_2.json", f"同名 json/md 均存在时应追加 _2: {p3.name}")

        # i) 业务失败（runs_dir 有效）：doctor 根目录不存在 → 失败阶段 + _summaries 落盘
        with FakeOpenListServer(files={"/盘/待整理/a.mp4": 10}, dirs=["/盘/已整理"]) as srv:
            cfg = base / "cfg_fail.json"
            _write_cfg(cfg, base, srv.url, source_root="/盘/不存在的源")
            runs_before = set((base / "runs" / "_summaries").glob("*_doctor*.json"))
            rc, out, err, _ = _invoke(["doctor", "--config", str(cfg)])
            blk = _block_of(out)
            after = set((base / "runs" / "_summaries").glob("*_doctor*.json"))
            new_files = sorted(after - runs_before)
            fdoc = json.loads(new_files[0].read_text(encoding="utf-8")) if new_files else {}
            check(rc == 1 and "结果：失败（退出码 1）" in blk and "失败阶段：" in blk
                  and "  - 失败（关键）：" in blk and "摘要：未生成" not in blk
                  and len(new_files) == 1 and fdoc.get("status") == "failed"
                  and fdoc.get("failed_stage") and fdoc.get("error")
                  and "source_root" in " ".join(fdoc.get("notes") or []),
                  f"doctor 业务失败总结异常: rc={rc} block={blk!r} new={new_files} doc={fdoc}")

        # i) FatalAbort（history-rebuild dest_root 不存在）：失败阶段 + _summaries 落盘
        with FakeOpenListServer(files={"/盘/待整理/a.mp4": 10}, dirs=["/盘/待整理"]) as srv:
            cfg = base / "cfg_fatal.json"
            _write_cfg(cfg, base, srv.url, history_db=str(base / "hist_fatal.sqlite3"))
            before = set((base / "runs" / "_summaries").glob("*_history-rebuild*.json"))
            rc, out, err, _ = _invoke(["history-rebuild", "--config", str(cfg)])
            after = set((base / "runs" / "_summaries").glob("*_history-rebuild*.json"))
            files = sorted(after - before)
            blk = _block_of(out)
            check(rc == 1 and "结果：失败（退出码 1）" in blk
                  and "失败阶段：扫描已整理目录" in blk and "错误：" in blk
                  and len(files) == 1,
                  f"FatalAbort 总结异常: rc={rc} block={blk!r} files={files} err={err[:200]!r}")

        # g) KeyboardInterrupt：退出码 130、结果：已中断
        orig_plan = cli.cmd_plan
        cli.cmd_plan = lambda _a: (_ for _ in ()).throw(KeyboardInterrupt())
        try:
            rc, out, err, _ = _invoke(["plan"])
        finally:
            cli.cmd_plan = orig_plan
        blk = _block_of(out)
        check(rc == 130 and "结果：已中断（退出码 130）" in blk and "失败阶段：初始化" in blk
              and "错误：用户中断" in blk and "摘要：未生成" in blk,
              f"KeyboardInterrupt 总结异常: rc={rc} out={out[-300:]!r} err={err[:200]!r}")

        # h) 一般异常含 Authorization Bearer secret：退出码 1、结果：失败、错误行不含 secret
        secret = "BEARER_SECRET_ABC_777"
        orig_plan = cli.cmd_plan
        cli.cmd_plan = lambda _a: (_ for _ in ()).throw(
            RuntimeError(f"boom Authorization: Bearer {secret}")
        )
        try:
            rc, out, err, _ = _invoke(["plan"])
        finally:
            cli.cmd_plan = orig_plan
        blk = _block_of(out)
        check(rc == 1 and "结果：失败（退出码 1）" in blk and "失败阶段：" in blk
              and "错误：" in blk and "boom" in blk and secret not in out + err
              and "***" in blk,
              f"一般异常总结/脱敏异常: rc={rc} block={blk!r} err={err[:300]!r}")
        task_summary.reset()


def _run_privacy_and_command_blocks_test(check):
    with tempfile.TemporaryDirectory() as td, _EnvGuard(Path(td) / "home"):
        base = Path(td).resolve()
        # j) 隐私模式：块内路径经 display_path 脱敏，但 summary.json 文件内仍是真实路径
        files = {"/盘/待整理/ABC-789-隐私标题.mp4": 1000}
        with FakeOpenListServer(files=files, dirs=["/盘/已整理"]) as srv:
            cfg = base / "config.json"
            _write_cfg(cfg, base, srv.url)
            run_priv = base / "rd_priv"
            rc, out, err, _ = _invoke([
                "plan", "--config", str(cfg), "--no-probe", "--run-dir", str(run_priv), "--privacy",
            ])
            blk = _block_of(out)
            run_line = _block_line(out, "运行目录：")
            rep_line = _block_line(out, "报告：")
            sum_line = _block_line(out, "摘要：")
            home_name = Path.home().name
            check(rc == 0 and "隐私标题" not in out and "/盘" not in out and TOKEN not in out
                  and run_line and rep_line and sum_line,
                  f"plan 隐私输出泄露或缺少块: rc={rc} block={blk[:400]!r}")
            check(all(str(base) not in ln and "/盘" not in ln and home_name not in ln
                      and "\\" not in ln
                      for ln in (run_line, rep_line, sum_line)),
                  f"隐私块路径未脱敏: {run_line!r} / {rep_line!r} / {sum_line!r}")
            check(run_line == f"运行目录：{run_priv.name}" and rep_line == "报告：report.md"
                  and sum_line == "摘要：summary.md",
                  f"隐私块路径应为 display_path 结果: {run_line!r} {rep_line!r} {sum_line!r}")
            pdoc = json.loads((run_priv / "summary.json").read_text(encoding="utf-8"))
            check(pdoc.get("privacy") is True
                  and pdoc.get("run_dir") == str(run_priv.resolve())
                  and pdoc.get("report_path") == str((run_priv / "report.md").resolve())
                  and (pdoc.get("summary_files") or {}).get("json") == str((run_priv / "summary.json").resolve())
                  and (pdoc.get("summary_files") or {}).get("md") == str((run_priv / "summary.md").resolve())
                  and "隐私标题" not in json.dumps(pdoc, ensure_ascii=False),
                  f"隐私模式 summary.json 应保留真实路径且不含文件名: {pdoc}")

            # l) 轻量命令（B 类）成功时不打印总结块、不写摘要文件；失败时仍输出块并落盘
            rc_a, out_a, err_a, _ = _invoke([
                "folder-rule", "add", "合集L/专项", "--version", "破解", "--config", str(cfg),
            ])
            check(rc_a == 0 and "任务总结报告" not in out_a and "已添加" in out_a
                  and not list((base / "runs" / "_summaries").glob("*_folder-rule*")),
                  f"folder-rule add 成功应静默无块无摘要: rc={rc_a} out={out_a[:200]!r} err={err_a[:200]!r}")
            rc_l, out_l, err_l, _ = _invoke(["folder-rule", "list", "--json", "--config", str(cfg)])
            try:
                listed = json.loads(out_l)
            except Exception:
                listed = None
            check(rc_l == 0 and listed == [{"folder": "合集L/专项", "version": "破解"}]
                  and "任务总结报告" not in out_l
                  and not list((base / "runs" / "_summaries").glob("*_folder-rule*")),
                  f"folder-rule list --json 应纯 JSON 且不写摘要: rc={rc_l} out={out_l[:200]!r}")
            rc_r, out_r, _, _ = _invoke(["folder-rule", "remove", "合集L/专项", "--config", str(cfg)])
            check(rc_r == 0 and "任务总结报告" not in out_r and "已移除" in out_r
                  and not list((base / "runs" / "_summaries").glob("*_folder-rule*")),
                  f"folder-rule remove 成功应静默无块无摘要: rc={rc_r} out={out_r[:200]!r}")
            before_fail = set((base / "runs" / "_summaries").glob("*_folder-rule*.json"))
            rc_f, out_f, _, _ = _invoke(["folder-rule", "remove", "不存在规则XY", "--config", str(cfg)])
            after_fail = set((base / "runs" / "_summaries").glob("*_folder-rule*.json"))
            blk_f = _block_of(out_f)
            check(rc_f == 2 and "结果：配置错误（退出码 2）" in blk_f
                  and "失败阶段：" in blk_f and "错误：" in blk_f
                  and len(after_fail - before_fail) == 1,
                  f"轻量命令失败仍应输出块并写摘要: rc={rc_f} block={blk_f!r} new={sorted(after_fail - before_fail)}")

        # k) selftest 跳过逻辑
        ap = cli.build_parser()
        check(cli._task_summary_enabled(ap.parse_args(["selftest"])) is False
              and cli._task_summary_enabled(ap.parse_args(["doctor"])) is True,
              "selftest 应跳过任务总结块，其它命令应启用")
        orig_self = cli.cmd_selftest
        cli.cmd_selftest = lambda _a: (print("SELFTEST-ONLY-OUTPUT"), 0)[1]
        try:
            rc, out, err, _ = _invoke(["selftest"])
        finally:
            cli.cmd_selftest = orig_self
        check(rc == 0 and "SELFTEST-ONLY-OUTPUT" in out and "任务总结报告" not in out
              and not list((base / "runs" / "_summaries").glob("*_selftest*")),
              f"selftest 不得输出总结块或写摘要: rc={rc} out={out[:200]!r}")
        task_summary.reset()


def _run_render_and_emit_unit_test(check):
    # m) finish/render_text 字段与行序、指标覆盖、多备注、超长错误截断、结果映射
    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()
        run_dir = base / "run_unit"
        run_dir.mkdir()
        task_summary.begin("plan")
        task_summary.set_stage("校验计划")
        task_summary.add("指标A", 1)
        task_summary.add("被跳过", None)
        task_summary.add("指标B", "3 条")
        task_summary.add("指标A", "2")
        task_summary.note("备注一")
        task_summary.note("备注二")
        task_summary.set_run_dir(run_dir)
        task_summary.set_report(run_dir / "report.md")
        task_summary.set_log(run_dir / "x.log")
        long_err = "line1\n  line2   " + ("x" * 700)
        summ = task_summary.finish(1, error=long_err)
        text = task_summary.render_text(summ)
        lines = text.splitlines()
        idx = {name: next((i for i, ln in enumerate(lines) if ln.startswith(name)), -1)
               for name in ("任务：", "时间：", "结果：", "指标：", "运行目录：", "报告：", "摘要：", "备注：")}
        check(summ["schema"] == "mdx-task-summary-v1" and summ["command"] == "plan"
              and summ["command_label"] == "只读计划（预览）" and summ["status"] == "failed"
              and summ["status_label"] == "失败" and summ["failed_stage"] == "校验计划"
              and summ["exit_code"] == 1 and summ["duration_seconds"] >= 0
              and summ["run_dir"] == str(run_dir.resolve())
              and summ["report_path"] == str((run_dir / "report.md").resolve())
              and summ["log_path"] == str((run_dir / "x.log").resolve())
              and summ["error"] and "\n" not in summ["error"] and len(summ["error"]) <= 500
              and summ["error"].startswith("line1 line2 ")
              and summ["metrics"] == [{"label": "指标A", "value": "2"}, {"label": "指标B", "value": "3 条"}]
              and summ["notes"] == ["备注一", "备注二"],
              f"finish 输出异常: {summ}")
        check(lines[0] == HEADER and lines[-1] == FOOTER
              and all(idx[name] >= 0 for name in idx)
              and idx["任务："] < idx["时间："] < idx["结果："] < idx["指标："] < idx["运行目录："]
              < idx["报告："] < idx["摘要："] < idx["备注："],
              f"render_text 行序异常: {lines}")
        check("任务：plan（只读计划（预览））" in text and "结果：失败（退出码 1）" in text
              and "失败阶段：校验计划" in text and "错误：line1 line2 " in text
              and "  - 指标A：2" in text and "  - 指标B：3 条" in text
              and "备注：备注一；备注二" in text
              and ("运行目录：" + str(run_dir.resolve())) in text,
              f"render_text 内容异常: {text}")

        # 无指标/无备注/未映射命令/成功映射
        task_summary.begin("unknown-cmd")
        s0 = task_summary.finish(0)
        t0 = task_summary.render_text(s0)
        check(s0["status"] == "success" and s0["status_label"] == "成功"
              and s0["failed_stage"] is None and s0["error"] is None and s0["metrics"] == []
              and "任务：unknown-cmd（unknown-cmd）" in t0 and "结果：成功（退出码 0）" in t0
              and "指标：无" in t0 and "运行目录：无" in t0 and "报告：无" in t0
              and "摘要：未生成" in t0 and "备注：无" in t0,
              f"空指标总结块异常: {s0}\n{t0}")

        # 结果映射：2→配置错误、130→已中断、set_outcome 覆盖、stage 参数覆盖
        task_summary.begin("apply")
        s2 = task_summary.finish(2)
        check(s2["status"] == "config_error" and s2["status_label"] == "配置错误"
              and s2["failed_stage"] == "初始化", f"退出码2映射异常: {s2}")
        task_summary.begin("apply")
        task_summary.set_outcome("success")
        s2o = task_summary.finish(2)
        check(s2o["status"] == "success" and s2o["status_label"] == "成功"
              and s2o["failed_stage"] is None, f"outcome 覆盖异常: {s2o}")
        task_summary.begin("plan")
        s130 = task_summary.finish(130)
        check(s130["status"] == "interrupted" and s130["status_label"] == "已中断",
              f"退出码130映射异常: {s130}")
        task_summary.begin("plan")
        task_summary.set_error("记录的错误")
        s_stage = task_summary.finish(1, stage="显式阶段")
        check(s_stage["failed_stage"] == "显式阶段" and s_stage["error"] == "记录的错误",
              f"set_error/stage 参数异常: {s_stage}")

        # n) emit 脱敏兜底：即使 error/notes 含 secret，stdout 与写入文件都不含 secret
        secret = "EMIT_SECRET_ABC123987"
        run_n = base / "run_n"
        run_n.mkdir()
        task_summary.begin("plan")
        task_summary.add("指标A", 1)
        task_summary.set_run_dir(run_n)
        task_summary.note(f"Authorization: Bearer {secret}")
        task_summary.set_error(f"boom token={secret}")
        sn = task_summary.finish(1)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            task_summary.emit(sn, privacy=False, secrets=[secret])
        out_n = buf.getvalue()
        jtext = (run_n / "summary.json").read_text(encoding="utf-8")
        mtext = (run_n / "summary.md").read_text(encoding="utf-8")
        jdoc = json.loads(jtext)
        check(secret not in out_n and secret not in jtext and secret not in mtext
              and "***" in out_n and "***" in jdoc.get("error", "")
              and "***" in (jdoc.get("notes") or [""])[0]
              and jdoc.get("privacy") is False
              and (jdoc.get("summary_files") or {}).get("json") == str((run_n / "summary.json").resolve()),
              f"emit 脱敏兜底异常: out={out_n[-300:]!r} err={jdoc.get('error')!r} note={jdoc.get('notes')}")
        check(out_n.startswith("\n" + HEADER), "emit 块前应有空行")
        # json_mode 不打印块但照常写文件
        run_j = base / "run_j"
        run_j.mkdir()
        task_summary.begin("plan")
        task_summary.add("指标A", 1)
        task_summary.set_run_dir(run_j)
        sj = task_summary.finish(0)
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            task_summary.emit(sj, privacy=False, secrets=[secret], json_mode=True)
        check(buf2.getvalue() == "" and (run_j / "summary.json").exists() and (run_j / "summary.md").exists()
              and (sj.get("summary_files") or {}).get("md") == str((run_j / "summary.md").resolve()),
              f"json_mode 应静默写文件: stdout={buf2.getvalue()!r} files={sj.get('summary_files')}")

        # emit 吞掉写文件异常：块里 摘要：未生成，且不抛异常
        not_dir = base / "not_a_dir"
        not_dir.write_text("x", encoding="utf-8")
        task_summary.begin("plan")
        task_summary.add("指标A", 1)
        task_summary.set_run_dir(not_dir)
        sf = task_summary.finish(0)
        buf3 = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf3):
                task_summary.emit(sf, privacy=False)
            raised = False
        except Exception:
            raised = True
        out_f = buf3.getvalue()
        check(not raised and "摘要：未生成" in out_f and "结果：成功（退出码 0）" in out_f
              and (sf.get("summary_files") or {}) == {"json": None, "md": None},
              f"emit 写盘失败应吞异常并显示未生成: raised={raised} out={out_f[-300:]!r}")
        task_summary.reset()


def _run_runs_dir_fallback_test(check):
    # r) runs_dir 解析：有效配置未写 runs_dir → 工具默认 runs 目录（Config.default_runs_dir）；
    #    自测隔离环境（MDX_SELFTEST_ACTIVE=1）不回落；显式 runs_dir 始终优先
    from ..config import Config

    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()
        cfg = base / "cfg_no_runs.json"
        _write_cfg(cfg, base, "http://127.0.0.1:9")
        doc = json.loads(cfg.read_text(encoding="utf-8"))
        doc.pop("runs_dir", None)
        cfg.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        check(not (Config.load(str(cfg), use_env=False).runs_dir), "前置：配置不应含显式 runs_dir")

        sentinel = base / "tool_default_runs"
        old_env = os.environ.pop("MDX_SELFTEST_ACTIVE", None)
        old_prop = Config.default_runs_dir
        try:
            Config.default_runs_dir = property(lambda self: sentinel)
            task_summary.begin("doctor", config_path=str(cfg))
            target = task_summary._resolve_summary_targets({"command": "doctor"})
            check(task_summary._resolve_runs_dir() == str(sentinel.resolve())
                  and target is not None and target[0].parent == (sentinel / "_summaries").resolve()
                  and target[1] == target[0].with_suffix(".md"),
                  f"有效配置未写 runs_dir 应回落工具默认 runs 目录: dir={task_summary._resolve_runs_dir()} "
                  f"target={target}")

            os.environ["MDX_SELFTEST_ACTIVE"] = "1"
            task_summary.begin("doctor", config_path=str(cfg))
            check(task_summary._resolve_runs_dir() is None
                  and task_summary._resolve_summary_targets({"command": "doctor"}) is None,
                  f"MDX_SELFTEST_ACTIVE=1 时不应回落工具默认 runs 目录: {task_summary._resolve_runs_dir()}")

            cfg_explicit = base / "cfg_explicit.json"
            _write_cfg(cfg_explicit, base, "http://127.0.0.1:9", runs_dir=str(base / "explicit_runs"))
            task_summary.begin("doctor", config_path=str(cfg_explicit))
            check(task_summary._resolve_runs_dir() == str((base / "explicit_runs").resolve()),
                  f"显式 runs_dir 应优先于自测保护: {task_summary._resolve_runs_dir()}")
        finally:
            Config.default_runs_dir = old_prop
            os.environ.pop("MDX_SELFTEST_ACTIVE", None)
            if old_env is not None:
                os.environ["MDX_SELFTEST_ACTIVE"] = old_env
            task_summary.reset()


def _run_tiering_and_retention_test(check):
    """A/B 分层：B 类成功静默、失败照常输出；_summaries 只保留最近 N 个摘要文件。"""
    a_ok = {"command": "organize", "exit_code": 0, "status": "success"}
    a_fail = {"command": "plan", "exit_code": 130, "status": "interrupted"}
    b_ok = {"command": "status", "exit_code": 0, "status": "success"}
    b_fail = {"command": "status", "exit_code": 1, "status": "failed"}
    b_cfg = {"command": "parse", "exit_code": 2, "status": "config_error"}
    check(task_summary.should_report(a_ok) and task_summary.should_report(a_fail)
          and not task_summary.should_report(b_ok)
          and task_summary.should_report(b_fail) and task_summary.should_report(b_cfg)
          and {"organize", "plan", "apply", "repair", "doctor", "audit", "prune-small", "purge",
               "history-import", "history-rebuild"} == set(task_summary.FULL_REPORT_COMMANDS)
          and "find" not in task_summary.FULL_REPORT_COMMANDS
          and not ({"status", "history", "parse", "privacy", "folder-rule", "config-init",
                    "config-set-dirs", "config-tgto", "config-threshold", "tgto-groups"} & task_summary.FULL_REPORT_COMMANDS),
          "should_report 分类/完整报告命令集合异常")

    with tempfile.TemporaryDirectory() as td, _EnvGuard(Path(td) / "home"):
        base = Path(td).resolve()
        # B 类成功：emit 直接返回，不打印、不写文件
        task_summary.begin("parse")
        task_summary.add("番号", "ABC-123")
        s_ok = task_summary.finish(0)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            task_summary.emit(s_ok, privacy=False)
        check(buf.getvalue() == "" and (s_ok.get("summary_files") or {}) == {"json": None, "md": None}
              and not (base / "runs").exists(),
              f"B 类成功不应输出或落盘: out={buf.getvalue()!r} files={s_ok.get('summary_files')}")
        # B 类失败：仍打印块（含失败阶段/错误），因无 runs_dir 显示 摘要：未生成
        task_summary.begin("parse")
        task_summary.set_stage("解析文件名")
        s_bad = task_summary.finish(2, error="坏参数")
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            task_summary.emit(s_bad, privacy=False)
        out2 = buf2.getvalue()
        check(out2.startswith("\n" + HEADER) and "结果：配置错误（退出码 2）" in out2
              and "失败阶段：解析文件名" in out2 and "错误：坏参数" in out2
              and "摘要：未生成" in out2,
              f"B 类失败仍应输出总结块: out={out2[-300:]!r}")

        # _prune_summaries：仅按命名匹配清理最旧文件，保留非本工具文件
        d = base / "prune"
        d.mkdir()
        for i in range(8):
            jp = d / f"20260101_00000{i}_doctor.json"
            mp = jp.with_suffix(".md")
            jp.write_text("{}", encoding="utf-8")
            mp.write_text("x", encoding="utf-8")
            os.utime(jp, (1000 + i, 1000 + i))
            os.utime(mp, (1000 + i, 1000 + i))
        (d / "keep_notes.txt").write_text("keep", encoding="utf-8")
        (d / "随便.md").write_text("keep", encoding="utf-8")
        task_summary._prune_summaries(d, keep_files=5)
        left = sorted(p.name for p in d.glob("20260101_*"))
        check(len(left) == 5 and "20260101_000007_doctor.json" in left
              and "20260101_000007_doctor.md" in left
              and "20260101_000000_doctor.json" not in left
              and not (d / "20260101_000000_doctor.md").exists()
              and (d / "keep_notes.txt").exists() and (d / "随便.md").exists(),
              f"_prune_summaries 应保留最新 5 个且不动其他文件: left={left}")
        task_summary._prune_summaries(d, keep_files=0)
        check(len(list(d.glob("20260101_*"))) == 5, "_prune_summaries(keep_files=0) 应视为不清理")

        # emit 写 _summaries 后会触发清理钩子（传入 _summaries 目录）
        calls = []
        orig = task_summary._prune_summaries

        def _rec(directory, keep_files=100):
            calls.append(Path(directory))

        runs2 = base / "runs2"
        (runs2 / "_summaries").mkdir(parents=True)
        cfg = base / "cfg_prune.json"
        _write_cfg(cfg, base, "http://127.0.0.1:9", runs_dir=str(runs2))
        task_summary._prune_summaries = _rec
        try:
            task_summary.begin("doctor", config_path=str(cfg))
            s_emit = task_summary.finish(0)
            task_summary.emit(s_emit, privacy=False, json_mode=True)
        finally:
            task_summary._prune_summaries = orig
        check(calls == [(runs2 / "_summaries").resolve()]
              and len(list((runs2 / "_summaries").glob("*_doctor.json"))) == 1,
              f"emit 写 _summaries 后应调用清理钩子: calls={calls}")
        task_summary.reset()


def _run_task_summary_test(check):
    _run_plan_and_apply_blocks_test(check)
    _run_exception_paths_test(check)
    _run_privacy_and_command_blocks_test(check)
    _run_render_and_emit_unit_test(check)
    _run_runs_dir_fallback_test(check)
    _run_tiering_and_retention_test(check)