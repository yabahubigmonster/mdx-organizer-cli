"""离线自测：cli.main() 端到端（本地回环假 OpenList，真实 urllib/配置文件/运行目录）。"""
from __future__ import annotations

import json
import os
import signal
import tempfile
from pathlib import Path

from .. import __version__
from ..config import Config
from ..history import HistoryDB
from .cli_support import IsolatedHome as _EnvGuard
from .cli_support import invoke_cli as _invoke
from .cli_support import write_test_config
from .fake_openlist import READ_PATHS, FakeOpenListServer

TOKEN = "CLI_SECRET_TOKEN_7k2m9q"


def _write_cfg(path: Path, base: Path, url: str, **overrides) -> None:
    write_test_config(path, base, url, TOKEN, **overrides)


def _run_cli_e2e_test(check):
    with tempfile.TemporaryDirectory() as td, _EnvGuard(Path(td) / "home"):
        base = Path(td).resolve()
        # ---------------- 参数解析/退出码 ----------------
        rc, out, err, code = _invoke(["--version"])
        check(code == 0 and out.strip() == f"MDx整理工具 {__version__}",
              f"--version 输出异常: code={code} out={out!r}")
        rc, out, err, code = _invoke(["--help"])
        check(code == 0 and "organize" in out and "config-init" in out and "doctor" in out
              and "repair" in out, f"--help 缺少子命令说明: {out[:200]!r}")
        for bad in ([], ["apply"], ["no-such-command"], ["plan", "--unknown-flag"]):
            rc, out, err, code = _invoke(bad)
            check(code == 2 and "usage" in (out + err).lower(),
                  f"参数错误 {bad} 应以 SystemExit(2) 退出: code={code} err={err[:120]!r}")

        cfg_path = base / "config.json"
        _write_cfg(cfg_path, base, "http://127.0.0.1:9", failed_root="/盘/识别失败")

        # ---------------- 配置损坏/缺失/无 token ----------------
        bad_cfg = base / "broken.json"
        bad_cfg.write_text("{not valid json", encoding="utf-8")
        rc, out, err, code = _invoke(["doctor", "--config", str(bad_cfg), "--json"])
        check(rc == 2 and "配置错误" in err and "Traceback" not in err,
              f"损坏配置应返回 2 并给出配置错误: rc={rc} err={err!r}")
        rc, out, err, code = _invoke(["doctor", "--config", str(base / "missing.json"), "--json"])
        check(rc == 2 and "配置文件不存在" in err,
              f"显式配置不存在应返回 2: rc={rc} err={err!r}")

        no_tok_cfg = base / "no_token.json"
        no_tok_cfg.write_text(json.dumps({
            "base_url": "http://127.0.0.1:9", "source_root": "/盘/待整理", "dest_root": "/盘/已整理",
            "history_db": "off", "spec_cache": "off", "probe_specs": False,
        }, ensure_ascii=False), encoding="utf-8")
        rc, out, err, code = _invoke(["doctor", "--config", str(no_tok_cfg)])
        check(rc == 2 and "配置错误" in err and "令牌" in err,
              f"无令牌应返回 2 并提示令牌: rc={rc} err={err!r}")

        nested_cfg = base / "nested.json"
        nested_cfg.write_text(json.dumps({
            "base_url": "http://127.0.0.1:9", "token": "t",
            "source_root": "/盘/源", "dest_root": "/盘/源/子",
            "history_db": "off", "spec_cache": "off", "probe_specs": False,
        }, ensure_ascii=False), encoding="utf-8")
        rc, out, err, code = _invoke(["doctor", "--config", str(nested_cfg)])
        check(rc == 2 and "嵌套" in err, f"根目录嵌套应返回 2: rc={rc} err={err!r}")

        # ---------------- doctor --json 正常/脱敏/失败不泄露 token ----------------
        with FakeOpenListServer(files={"/盘/待整理/a.mp4": 10},
                                dirs=["/盘/已整理", "/盘/识别失败"]) as srv:
            cfg_doc = json.loads(cfg_path.read_text(encoding="utf-8"))
            _write_cfg(cfg_path, base, srv.url, failed_root="/盘/识别失败")
            rc, out, err, _ = _invoke(["doctor", "--config", str(cfg_path), "--json"])
            try:
                doc = json.loads(out)
            except Exception:
                doc = {}
            checks = {c.get("name"): c for c in doc.get("checks", [])}
            check(rc == 0 and doc.get("ok") is True and doc.get("version") == __version__
                  and doc.get("base_url") == srv.url and "privacy" in doc,
                  f"doctor --json 正常结果异常: rc={rc} doc={doc!r}")
            check({"config", "ffprobe", "history_db", "spec_cache", "runs_dir", "report_retention",
                   "openlist", "source_root", "dest_root", "failed_root"} <= set(checks),
                  f"doctor 检查项缺失: {sorted(checks)}")
            check(checks.get("ffprobe", {}).get("ok") is True
                  and "probe_specs=false" in checks.get("ffprobe", {}).get("detail", ""),
                  f"probe_specs=false 时 ffprobe 检查应直接通过: {checks.get('ffprobe')}")
            check(TOKEN not in out and cfg_doc.get("token_enc"),
                  "doctor --json 不得泄露令牌")
            check(all(p in READ_PATHS for p in srv.request_paths()),
                  f"doctor 应只发只读请求: {srv.request_paths()}")
            check(srv.request_paths().count("/api/fs/list") >= 3,
                  "doctor 应浅层列举 source/dest/failed 三个根")

            rc, out, err, _ = _invoke(["doctor", "--config", str(cfg_path), "--json", "--privacy"])
            try:
                priv_doc = json.loads(out)
            except Exception:
                priv_doc = {}
            check(rc == 0 and priv_doc.get("ok") is True and priv_doc.get("privacy") is True
                  and priv_doc.get("base_url") == "已隐藏"
                  and priv_doc.get("source_root") == "已隐藏"
                  and priv_doc.get("dest_root") == "已隐藏"
                  and priv_doc.get("failed_root") == "已隐藏",
                  f"doctor --privacy 应隐藏路径/URL: {priv_doc!r}")
            check("/盘" not in out and srv.url not in out and TOKEN not in out,
                  f"doctor --privacy 输出不应含路径/URL/token: {out[:300]!r}")

            rc, out, err, _ = _invoke(["doctor", "--config", str(cfg_path)])
            check(rc == 0 and "环境自检：通过" in out and "[OK] openlist" in out,
                  f"doctor 文本输出异常: rc={rc} out={out[:300]!r}")

            # 失败路径：服务端在错误 detail 中回显 token，输出仍需清洗
            srv.reset_requests()
            srv.fail_hook = lambda p, b: (
                200, {"code": 500, "message": f"invalid token {TOKEN} rejected", "data": None})
            rc, out, err, _ = _invoke(["doctor", "--config", str(cfg_path), "--json"])
            try:
                fail_doc = json.loads(out)
            except Exception:
                fail_doc = {}
            fchecks = {c.get("name"): c for c in fail_doc.get("checks", [])}
            check(rc == 1 and fail_doc.get("ok") is False and fchecks.get("openlist", {}).get("ok") is False
                  and fchecks.get("source_root", {}).get("ok") is False
                  and fchecks.get("dest_root", {}).get("ok") is False,
                  f"doctor OpenList 失败应判定未通过: rc={rc} doc={fail_doc!r}")
            check(TOKEN not in out, f"doctor 失败输出泄露 token: {out[:300]!r}")

            rc, out, err, _ = _invoke(["doctor", "--config", str(cfg_path), "--json", "--privacy"])
            try:
                fail_priv = json.loads(out)
            except Exception:
                fail_priv = {}
            check(rc == 1 and TOKEN not in out and "/盘" not in out
                  and fail_priv.get("ok") is False,
                  f"doctor --privacy 失败输出应完全脱敏: {out[:300]!r}")
            srv.fail_hook = None

            # no token 配置在真实服务器场景下也不应发出 HTTP 请求
            srv.reset_requests()
            no_tok_server_cfg = base / "no_token2.json"
            no_tok_server_cfg.write_text(json.dumps({
                "base_url": srv.url, "source_root": "/盘/待整理", "dest_root": "/盘/已整理",
                "history_db": "off", "spec_cache": "off", "probe_specs": False,
            }, ensure_ascii=False), encoding="utf-8")
            rc, out, err, _ = _invoke(["doctor", "--config", str(no_tok_server_cfg)])
            check(rc == 2 and not srv.requests, "无令牌时 doctor 不应发出任何 HTTP 请求")

        # ---------------- plan 只读 / apply 缺 --yes 零写请求 / apply --yes ----------------
        files = {"/盘/待整理/ABC-123-秘密标题.mp4": 1000, "/盘/待整理/未识别文件.mp4": 100}
        with FakeOpenListServer(files=files, dirs=["/盘/已整理"]) as srv:
            cfg_path = base / "config.json"
            _write_cfg(cfg_path, base, srv.url)
            run_dir = base / "rd"
            rc, out, err, _ = _invoke([
                "plan", "--config", str(cfg_path), "--no-probe", "--run-dir", str(run_dir), "--json",
            ])
            plan_path = run_dir / "plan.json"
            plan = json.loads(plan_path.read_text(encoding="utf-8")) if plan_path.exists() else {}
            check(rc == 0 and plan.get("plan_version") == 19 and plan_path.exists()
                  and "ltx_source_folders" not in plan
                  and (run_dir / "plan.csv").exists() and (run_dir / "report.md").exists(),
                  f"plan 应成功生成计划三件套: rc={rc} err={err[:200]!r}")
            check(plan.get("summary", {}).get("archive_count") == 1
                  and plan.get("summary", {}).get("failed_count") == 1,
                  f"plan 摘要计数异常: {plan.get('summary')}")
            check(all(p in READ_PATHS for p in srv.request_paths()) and not srv.write_requests(),
                  f"plan 必须只读（禁止任何写接口）: {srv.request_paths()}")
            check('"privacy": false' in out and '"summary"' in out, "plan --json 应输出 JSON 摘要")

            # 非 JSON 文本输出
            run_text = base / "rd_text"
            rc, out, err, _ = _invoke([
                "plan", "--config", str(cfg_path), "--no-probe", "--run-dir", str(run_text),
            ])
            check(rc == 0 and "待归档" in out and "待回收" in out and "识别失败" in out
                  and "计划已生成" in out,
                  f"plan 文本输出异常: rc={rc} out={out[:300]!r}")
            check(all(p in READ_PATHS for p in srv.request_paths()), "plan 文本模式也必须只读")

            # 隐私模式（JSON + 文本）：终端脱敏、本地明细完整
            run_priv = base / "rd_priv"
            rc, out, err, _ = _invoke([
                "plan", "--config", str(cfg_path), "--no-probe", "--run-dir", str(run_priv),
                "--privacy", "--json",
            ])
            check(rc == 0 and "秘密标题" not in out and "/盘" not in out and TOKEN not in out,
                  f"plan --privacy --json 终端输出泄露敏感信息: {out[:400]!r}")
            local_plan = (run_priv / "plan.json").read_text(encoding="utf-8")
            check("秘密标题" in local_plan and "/盘/待整理" in local_plan,
                  "隐私模式下本地 plan.json 仍应保留完整明细")
            run_priv_text = base / "rd_priv_text"
            rc, out, err, _ = _invoke([
                "plan", "--config", str(cfg_path), "--no-probe", "--run-dir", str(run_priv_text),
                "--privacy",
            ])
            check(rc == 0 and "秘密标题" not in out and "/盘" not in out
                  and "计划已生成" in out and "完整报告" in out,
                  f"plan --privacy 文本输出异常或泄露: rc={rc} out={out[:400]!r}")

            # apply 缺 --yes：绝不发请求、不写进度
            srv.reset_requests()
            rc, out, err, _ = _invoke(["apply", str(plan_path), "--config", str(cfg_path)])
            check(rc == 2 and "未执行" in out and "--yes" in out,
                  f"apply 缺 --yes 应返回 2 并提示未执行: rc={rc} out={out[:200]!r}")
            check(not srv.requests, f"apply 缺 --yes 不得发出任何请求: {srv.request_paths()}")
            check(not (run_dir / "progress.json").exists() and not (run_dir / "exec_summary.json").exists(),
                  "apply 缺 --yes 不得写进度/汇总文件")

            # apply --yes：真实执行（mkdir/move/rename + 写后回读 + 历史库）
            srv.reset_requests()
            rc, out, err, _ = _invoke(["apply", str(plan_path), "--config", str(cfg_path), "--yes"])
            check(rc == 0 and "执行并复核通过" in out,
                  f"apply --yes 应成功并复核通过: rc={rc} err={err[:300]!r} out={out[-300:]!r}")
            nodes = srv.snapshot_nodes()
            check("/盘/已整理/其他/ABC/ABC-123/ABC-123.mp4" in nodes
                  and "/盘/待整理/ABC-123-秘密标题.mp4" not in nodes,
                  f"apply 应把视频移动到目标目录: {sorted(nodes)}")
            check("/盘/待整理/[失败-番号无法识别] 未识别文件.mp4" in nodes,
                  "apply 应对无法识别视频原地加失败前缀")
            paths = srv.request_paths()
            check("/api/fs/mkdir" in paths and "/api/fs/move" in paths and "/api/fs/rename" in paths,
                  f"apply 应包含真实写请求: {paths}")
            check((run_dir / "exec_summary.json").exists() and (run_dir / "actions.jsonl").exists()
                  and (run_dir / "progress.json").exists(),
                  "apply 应写入进度/动作/汇总文件")
            summary = json.loads((run_dir / "exec_summary.json").read_text(encoding="utf-8"))
            check(summary.get("errors") == [] and summary.get("counts", {}).get("archive_files_done") == 1,
                  f"exec_summary 异常: {summary.get('errors')}/{summary.get('counts')}")
            hist = HistoryDB.open_existing(base / "history.sqlite3")
            try:
                check(hist is not None and hist.count() == 1, "apply 成功后应写入历史库")
            finally:
                if hist is not None:
                    hist.close()

            # status：普通/隐私 JSON 与文本
            rc, out, err, _ = _invoke(["status", str(run_dir), "--config", str(cfg_path), "--json"])
            try:
                status_doc = json.loads(out)
            except Exception:
                status_doc = {}
            check(rc == 0 and status_doc.get("progress") and status_doc.get("summary")
                  and status_doc["summary"].get("errors") == [],
                  f"status --json 应返回进度与汇总: rc={rc} out={out[:300]!r}")
            check("/盘" in out, "非隐私 status 应显示完整运行目录/路径")
            rc, out, err, _ = _invoke(["status", str(run_dir), "--config", str(cfg_path), "--json", "--privacy"])
            try:
                status_priv = json.loads(out)
            except Exception:
                status_priv = {}
            check(rc == 0 and status_priv.get("progress") and status_priv.get("summary")
                  and "秘密标题" not in out and "/盘" not in out and str(base) not in out,
                  f"status --privacy 应脱敏: {out[:400]!r}")
            rc, out, err, _ = _invoke(["status", str(run_dir), "--config", str(cfg_path), "--privacy"])
            check(rc == 0 and "运行目录：" in out and "秘密标题" not in out and "/盘" not in out,
                  f"status --privacy 文本输出异常: {out[:300]!r}")
            rc, out, err, _ = _invoke(["status", str(run_dir), "--config", str(cfg_path)])
            check(rc == 0 and "完成时间：" in out and "秘密标题" not in out,
                  f"status 文本输出异常: rc={rc} out={out[:300]!r}")
            empty_run = base / "empty_run"
            empty_run.mkdir()
            rc, out, err, _ = _invoke(["status", str(empty_run), "--config", str(cfg_path), "--json"])
            check(rc == 0 and json.loads(out).get("progress") is None,
                  f"空运行目录 status 应返回空进度: rc={rc} out={out[:200]!r}")

        # ---------------- apply --privacy 端到端 ----------------
        with FakeOpenListServer(files={"/盘/待整理/ABC-555-隐私标题.mp4": 500},
                                dirs=["/盘/已整理"]) as srv:
            cfg_path = base / "config.json"
            _write_cfg(cfg_path, base, srv.url, history_db=str(base / "hist2.sqlite3"))
            run_dir = base / "rd_apply_priv"
            rc, out, err, _ = _invoke([
                "plan", "--config", str(cfg_path), "--no-probe", "--run-dir", str(run_dir), "--privacy",
            ])
            check(rc == 0, f"隐私计划生成失败: rc={rc} err={err[:200]!r}")
            rc, out, err, _ = _invoke([
                "apply", str(run_dir / "plan.json"), "--config", str(cfg_path), "--yes", "--privacy",
            ])
            check(rc == 0 and "执行并复核通过" in out
                  and "隐私标题" not in out and "/盘" not in out and "完整明细报告" in out,
                  f"apply --privacy 输出异常或泄露: rc={rc} out={out[-400:]!r}")
            check("隐私标题" in (run_dir / "plan.json").read_text(encoding="utf-8")
                  and "/盘/待整理" in (run_dir / "report.md").read_text(encoding="utf-8"),
                  "apply 隐私模式本地 plan.json/report.md 应保留完整明细")

        # ---------------- config-init 经由 cli.main ----------------
        home = Path(td) / "home2"
        with _EnvGuard(home):
            new_cfg = base / "new_config.json"
            common = [
                "config-init", "--output", str(new_cfg), "--base-url", "http://127.0.0.1:5244",
                "--token", TOKEN, "--source-root", "/盘/源", "--dest-root", "/盘/目标",
                "--failed-root", "", "--history-db", str(base / "new_hist.sqlite3"),
                "--spec-cache", str(base / "new_spec.json"), "--ffprobe-path", "auto",
                "--report-retention", "0",
            ]
            rc, out, err, _ = _invoke(common)
            check(rc == 0 and new_cfg.exists() and "已生成配置" in out,
                  f"config-init 应成功创建配置: rc={rc} err={err[:300]!r}")
            text = new_cfg.read_text(encoding="utf-8")
            raw = json.loads(text)
            check(TOKEN not in text and raw.get("token_enc") and "token" not in raw
                  and raw.get("config_version") == 2 and "temp_root" not in raw,
                  "config-init 落盘配置应加密令牌、无明文、不写 temp_root")
            check(Config.load(str(new_cfg), use_env=False).token == TOKEN,
                  "config-init 生成配置应可解密回原令牌")

            rc, out, err, _ = _invoke(common)
            check(rc == 2 and "配置文件已存在" in err, f"重复 config-init 无 --force 应拒绝: rc={rc} err={err!r}")
            check(new_cfg.read_text(encoding="utf-8") == text, "被拒绝时不得改动已有配置")

            changed = list(common)
            idx = changed.index("/盘/目标")
            changed[idx] = "/盘/新目标"
            rc, out, err, _ = _invoke(changed + ["--force"])
            check(rc == 2 and "确认修改目录" in err and "/盘/目标" in new_cfg.read_text(encoding="utf-8"),
                  f"--force 改目录但无二次确认应拒绝: rc={rc} err={err!r}")

            rc, out, err, _ = _invoke(common + ["--force"])
            backups = sorted(new_cfg.parent.glob("new_config.json.bak_*"))
            check(rc == 0 and "原配置已备份" in out and backups,
                  f"--force 同目录重跑应成功并备份旧配置: rc={rc} out={out[:200]!r}")
            if backups:
                btext = backups[-1].read_text(encoding="utf-8")
                check(TOKEN not in btext, "配置备份不得包含明文令牌")

            rc, out, err, _ = _invoke([
                "config-init", "--output", str(base / "incomplete.json"),
                "--base-url", "http://127.0.0.1:5244", "--token", TOKEN,
                "--dest-root", "/盘/目标", "--history-db", str(base / "h.sqlite3"),
                "--spec-cache", str(base / "s.json"),
            ])
            check(rc == 2 and "缺少必要参数" in err, f"缺 source_root 应返回 2: rc={rc} err={err!r}")

        # ---------------- parse / folder-rule 经由 cli.main ----------------
        cfg_path = base / "fr_config.json"
        _write_cfg(cfg_path, base, "http://127.0.0.1:9")
        rc, out, err, _ = _invoke(["parse", "--config", str(cfg_path), "ABC-123-秘密标题.mp4"])
        check(rc == 0 and "ABC-123" in out and "目标名=" in out and "秘密标题" in out,
              f"parse 文本输出异常: rc={rc} out={out!r}")
        rc, out, err, _ = _invoke(["parse", "--privacy", "--config", str(cfg_path), "ABC-123-秘密标题.mp4"])
        check(rc == 0 and "ABC-123" in out and "秘密标题" not in out and "目标名" not in out,
              f"parse --privacy 文本输出应脱敏: rc={rc} out={out!r}")
        rc, out, err, _ = _invoke(["parse", "--config", str(bad_cfg), "ABC-123.mp4"])
        check(rc == 2 and "配置错误" in err, f"parse 显式损坏配置应返回 2: rc={rc} err={err!r}")

        rc, out, err, _ = _invoke([
            "folder-rule", "add", "合集A/专项", "--version", "破解", "--config", str(cfg_path),
        ])
        check(rc == 0 and "已添加" in out, f"folder-rule add 失败: rc={rc} out={out!r} err={err[:200]!r}")
        rc, out, err, _ = _invoke(["folder-rule", "list", "--json", "--config", str(cfg_path)])
        listed = json.loads(out) if rc == 0 else []
        check(rc == 0 and listed == [{"folder": "合集A/专项", "version": "破解"}],
              f"folder-rule list --json 异常: {out!r}")
        rc, out, err, _ = _invoke(["folder-rule", "list", "--privacy", "--config", str(cfg_path)])
        check(rc == 0 and "合集A" not in out and "破解" in out and "已隐藏" in out,
              f"folder-rule list --privacy 应隐藏文件夹: {out!r}")
        rc, out, err, _ = _invoke([
            "folder-rule", "add", "合集A/专项", "--version", "LTX", "--config", str(cfg_path),
        ])
        check(rc == 0 and "已更新" in out, f"folder-rule 覆盖更新失败: rc={rc} out={out!r}")
        rc, out, err, _ = _invoke(["folder-rule", "remove", "合集A/专项", "--config", str(cfg_path)])
        check(rc == 0 and "已移除" in out, f"folder-rule remove 失败: rc={rc} out={out!r}")
        rc, out, err, _ = _invoke(["folder-rule", "remove", "合集A/专项", "--config", str(cfg_path)])
        check(rc == 2 and "未找到" in err, f"移除不存在规则应返回 2: rc={rc} err={err!r}")
        rc, out, err, _ = _invoke(["folder-rule", "list", "--json", "--config", str(cfg_path)])
        check(rc == 0 and json.loads(out) == [], "移除后规则列表应为空")


def _run_sigterm_handler_test(check):
    """SIGTERM 可控中断：处理器转换为 KeyboardInterrupt；POSIX 主线程可安装/恢复，Windows 不注册。"""
    from .. import cli
    try:
        cli._sigterm_to_keyboard_interrupt(signal.SIGTERM, None)
        raised = False
    except KeyboardInterrupt:
        raised = True
    check(raised, "SIGTERM handler 应转换为 KeyboardInterrupt（走既有 130 中断路径）")
    if os.name != "posix":
        prev = signal.getsignal(signal.SIGTERM)
        check(cli._install_sigterm_handler() is None, "Windows 不应注册 SIGTERM handler")
        check(cli._install_sigterm_handler() is None, "Windows 重复调用仍应返回 None")
        check(signal.getsignal(signal.SIGTERM) == prev, "Windows 不应改动 SIGTERM 处理器")
        return
    import threading
    if threading.current_thread() is not threading.main_thread():
        check(cli._install_sigterm_handler() is None, "非主线程不应注册 SIGTERM handler")
        return
    prev = signal.getsignal(signal.SIGTERM)
    restore = cli._install_sigterm_handler()
    try:
        check(restore is not None and signal.getsignal(signal.SIGTERM) is cli._sigterm_to_keyboard_interrupt,
              "POSIX 主线程应安装 SIGTERM → KeyboardInterrupt 处理器")
        caught = False
        try:
            os.kill(os.getpid(), signal.SIGTERM)
        except KeyboardInterrupt:
            caught = True
        check(caught, "收到 SIGTERM 应抛 KeyboardInterrupt，保留 progress.json 并返回 130")
    finally:
        if restore is not None:
            restore()
    check(signal.getsignal(signal.SIGTERM) == prev, "SIGTERM handler 恢复后应还原原处理器")