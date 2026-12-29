"""离线自测：番号归一化、find 只读定位、purge 定向删除/保护层/备份事务/隐私与产物。"""
from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from ..history import HistoryDB
from ..naming import number_match_keys, numbers_match
from ..openlist import RateLimiter
from ..privacy import scrub_secrets
from .cli_support import IsolatedHome, invoke_cli, write_test_config
from .fake_openlist import READ_PATHS, FakeOpenListServer

TOKEN = "PURGE_FIND_SECRET_TOKEN_8842"
DEST = "/盘/已整理"
PHRASE = "确认删除已整理文件"
WARN_LINE = "警告：这是对已整理目录的删除操作，删除有风险，别拿一时圣贤当永久！！！"
MAIN_REL = "其他/259LUXU/259LUXU-0254"
MAIN_DIR = f"{DEST}/{MAIN_REL}"


def _find_files() -> dict[str, int]:
    return {
        f"{MAIN_DIR}/259LUXU-0254.mp4": 1000,
        f"{MAIN_DIR}/259LUXU-0254-C.srt": 20,
        f"{MAIN_DIR}/259LUXU-0254.nfo": 30,
        f"{MAIN_DIR}/cover.jpg": 40,
        f"{DEST}/LTX/LUXU-254/LUXU-254-C.mp4": 500,
        f"{DEST}/LTX/LUXU-254.mp4": 200,
        f"{DEST}/LTX/ABP-146/ABP-146-标题.mp4": 300,
    }


def _purge_files() -> dict[str, int]:
    return {
        f"{MAIN_DIR}/259LUXU-0254.mp4": 1000,
        f"{MAIN_DIR}/259LUXU-0254-C.srt": 20,
        f"{MAIN_DIR}/259LUXU-0254.nfo": 30,
        f"{MAIN_DIR}/cover.jpg": 40,
        f"{DEST}/其他/259LUXU/259LUXU-9999/keep.mp4": 800,
        f"{DEST}/LTX/LUXU-254.mp4": 200,
        f"{DEST}/LTX/ABP-146/ABP-146-标题.mp4": 300,
        f"{DEST}/其他/FAM/FAM-001/f.mp4": 100,
        f"{DEST}/LTX/FILEDIR/keep.mp4": 111,
        f"{DEST}/LTX/FILEDIR/target.mp4": 222,
        f"{DEST}/LTX/DIR1/top.jpg": 33,
        f"{DEST}/LTX/DIR1/sub/a.mp4": 44,
        f"{DEST}/LTX/DIR1/sub/b.srt": 5,
    }


def _hist_row(number: str, target_path: str, size: int, *, part: int | None = None) -> dict[str, Any]:
    rel_full = target_path[len(DEST) + 1:] if target_path.startswith(DEST + "/") else target_path
    folder_rel, _, target_name = rel_full.rpartition("/")
    return {
        "number": number, "extra": "", "part": part, "mosaic": "", "subtitle": False,
        "size": size, "size_bytes": size, "category": "LTX" if folder_rel.startswith("LTX") else "其他",
        "target_path": target_path, "folder_rel": folder_rel, "target_name": target_name,
        "path": target_path, "name": target_name, "ext": ".mp4", "kind": "catalog",
        "attributes": {}, "resolution": None, "resolution_height": None,
    }


def _make_history(path: Path, rows: list[dict[str, Any]]) -> None:
    db = HistoryDB(str(path), readonly=False)
    try:
        for row in rows:
            db.record_success(row)
    finally:
        db.close()


def _hist_numbers(path: Path) -> set[str]:
    conn = sqlite3.connect(str(path))
    try:
        return {str(r[0]) for r in conn.execute("SELECT number FROM organized_videos").fetchall()}
    finally:
        conn.close()


def _test_number_keys(check: Any) -> None:
    variants = ["259LUXU-0254", "LUXU-0254", "LUXU-254", "259LUXU-254"]
    check(all(
        numbers_match(a, b) and numbers_match(b, a)
        for a in variants for b in variants
    ), "LUXU 四种番号写法应两两互相匹配")
    keys = number_match_keys(" 259luxu-0254 ")
    check("259LUXU-0254" in keys and "LUXU-254" in keys, f"raw/归一身份键缺失: {keys}")
    check(numbers_match("ABP-146", "abp146") and numbers_match("ABP-146", "abp-146"),
          "ABP-146 应与 abp146 匹配")
    check(not numbers_match("ABP-146", "ABP-1461")
          and not numbers_match("ABP-146", "ABP-1460")
          and not numbers_match("ABP-146", "XYZ-146"),
          "ABP-146 不应误配 1461 或其他番号族")
    check(not numbers_match("非番号文本", "LUXU-254")
          and not numbers_match("另一个说明", "非番号文本")
          and not numbers_match("", ""), "非番号文本与空串不得误配")


def _test_find_cli(check: Any) -> None:
    with tempfile.TemporaryDirectory() as td, IsolatedHome(Path(td) / "home"):
        base = Path(td).resolve()
        hist = base / "history.sqlite3"
        main_target = f"{MAIN_DIR}/259LUXU-0254.mp4"
        missing_target = f"{MAIN_DIR}/missing-sub/LUXU-0254.mp4"
        _make_history(hist, [
            _hist_row("259LUXU-0254", main_target, 1000),
            # part 不同使同归一身份下的两条历史记录共存，继续覆盖 present/missing 两状态核验
            _hist_row("LUXU-0254", missing_target, 600, part=2),
        ])
        with FakeOpenListServer(files=_find_files()) as srv:
            cfg = base / "config.json"
            write_test_config(cfg, base, srv.url, TOKEN, history_db=str(hist), spec_cache="off")

            srv.reset_requests()
            rc, out, err, _ = invoke_cli([
                "find", "--config", str(cfg), "--number", "LUXU-254", "--json",
            ])
            doc = json.loads(out) if out.strip().startswith("{") else {}
            statuses = {m.get("cloud_status") for m in doc.get("history_matches") or []}
            kinds = {f.get("kind") for d in doc.get("directories") or [] for f in d.get("files") or []}
            check(
                rc == 0 and doc.get("history_enabled") is True and doc.get("scan_used") is False
                and len(doc.get("history_matches") or []) == 2 and statuses == {"present", "missing"}
                and len(doc.get("directories") or []) == 1
                and doc["directories"][0].get("in_history") is True
                and doc.get("total_files") == 4 and kinds == {"video", "subtitle", "aux"}
                and doc.get("number_keys"),
                f"find 历史库命中/云端核验异常: rc={rc} doc={doc} err={err[:200]!r}",
            )
            check(not srv.write_requests() and all(p in READ_PATHS for p in srv.request_paths()),
                  f"find 不得产生任何写请求: {srv.request_paths()}")

            srv.reset_requests()
            rc, out, err, _ = invoke_cli([
                "find", "--config", str(cfg), "--number", "LUXU-254", "--scan", "--json",
            ])
            sdoc = json.loads(out) if out.strip().startswith("{") else {}
            dir_paths = [d.get("rel_path") for d in sdoc.get("directories") or []]
            loose_paths = [f.get("rel_path") for f in sdoc.get("loose_files") or []]
            check(
                rc == 0 and sdoc.get("scan_used") is True
                and MAIN_REL in dir_paths and "LTX/LUXU-254" in dir_paths
                and dir_paths.count(MAIN_REL) == 1
                and loose_paths == ["LTX/LUXU-254.mp4"] and sdoc.get("total_files") == 6
                and not srv.write_requests(),
                f"find --scan 兜底/去重异常: rc={rc} dirs={dir_paths} loose={loose_paths} doc={sdoc}",
            )

            rc, out, err, _ = invoke_cli([
                "find", "--config", str(cfg), "--number", "LUXU-254", "--scan",
            ])
            check(rc == 0 and "查询番号：LUXU-254" in out and "259LUXU-0254.mp4" in out
                  and "cover.jpg" in out and "任务：find" not in out and "任务总结报告" not in out
                  and not list((base / "runs" / "_summaries").glob("*_find.json")),
                  f"find 文本输出或 B 类成功静默异常: rc={rc} out={out[-500:]!r}")

            rc, out, err, _ = invoke_cli([
                "find", "--config", str(cfg), "--number", "LUXU-254", "--scan", "--privacy",
            ])
            check(rc == 0 and "查询番号：LUXU-254" in out and "259LUXU-0254" not in out
                  and "cover.jpg" not in out and "/盘" not in out and "video" in out,
                  f"find 隐私文本泄露或缺计数: rc={rc} out={out[:500]!r}")

            rc, out, err, _ = invoke_cli([
                "find", "--config", str(cfg), "--number", "LUXU-254", "--scan",
                "--privacy", "--json",
            ])
            blob = json.dumps(json.loads(out) if out.strip().startswith("{") else {}, ensure_ascii=False)
            check(rc == 0 and out.lstrip().startswith("{") and "任务总结" not in out
                  and "259LUXU-0254" not in blob and "LUXU-254.mp4" not in blob
                  and "/盘" not in blob and TOKEN not in blob and '"kind": "video"' in out,
                  f"find --privacy --json 泄露或混入总结块: rc={rc} out={out[:500]!r}")

            rc, out, err, _ = invoke_cli([
                "find", "--config", str(cfg), "--number", "LUXU-254", "--privacy",
            ])
            check(rc == 0 and "历史 #1" in out and "missing" in out and "present" in out,
                  f"find 隐私文本历史状态异常: rc={rc} out={out[:500]!r}")

            # 空库兜底：历史库启用但无匹配行时自动扫描
            empty_hist = base / "empty_history.sqlite3"
            _make_history(empty_hist, [])
            cfg_empty = base / "cfg_empty_hist.json"
            write_test_config(cfg_empty, base, srv.url, TOKEN, history_db=str(empty_hist), spec_cache="off")
            rc, out, err, _ = invoke_cli([
                "find", "--config", str(cfg_empty), "--number", "LUXU-254", "--json",
            ])
            edoc = json.loads(out) if out.strip().startswith("{") else {}
            check(rc == 0 and edoc.get("history_matches") == [] and edoc.get("scan_used") is True
                  and any(d.get("rel_path") == MAIN_REL for d in edoc.get("directories") or []),
                  f"find 历史库无命中兜底扫描异常: rc={rc} doc={edoc}")

            # 关闭历史库时 history_enabled=False 且扫描
            cfg_off = base / "cfg_hist_off.json"
            write_test_config(cfg_off, base, srv.url, TOKEN, history_db="off", spec_cache="off")
            rc, out, err, _ = invoke_cli([
                "find", "--config", str(cfg_off), "--number", "LUXU-254", "--json",
            ])
            odoc = json.loads(out) if out.strip().startswith("{") else {}
            check(rc == 0 and odoc.get("history_enabled") is False and odoc.get("scan_used") is True,
                  f"find history_db=off 语义异常: rc={rc} doc={odoc}")

            # dest_root 不存在导致扫描 errors → 退出 1 且 stdout 纯 JSON
            cfg_bad_root = base / "cfg_bad_root.json"
            write_test_config(cfg_bad_root, base, srv.url, TOKEN,
                              dest_root="/盘/不存在的已整理目录", history_db="off", spec_cache="off")
            srv.reset_requests()
            rc, out, err, _ = invoke_cli([
                "find", "--config", str(cfg_bad_root), "--number", "LUXU-254", "--scan", "--json",
            ])
            bdoc = json.loads(out) if out.strip().startswith("{") else {}
            check(rc == 1 and bdoc.get("errors") and out.lstrip().startswith("{")
                  and "任务总结报告" not in out and not srv.write_requests(),
                  f"find 扫描 errors 应返回 1 且纯 JSON: rc={rc} out={out[:300]!r}")

            rc, out, err, _ = invoke_cli([
                "find", "--config", str(cfg), "--number", "   ", "--json",
            ])
            check(rc == 2 and "非空番号" in err and not srv.write_requests(),
                  f"find 空 --number 应配置错误退出 2: rc={rc} err={err!r}")

            summaries = list((base / "runs" / "_summaries").glob("*_find.json"))
            check(len(summaries) >= 1, f"find 失败至少应写一次摘要: {summaries}")


def _test_purge_validation_and_preview(check: Any) -> None:
    with tempfile.TemporaryDirectory() as td, IsolatedHome(Path(td) / "home"):
        base = Path(td).resolve()
        with FakeOpenListServer(files=_purge_files()) as srv:
            cfg = base / "config.json"
            write_test_config(cfg, base, srv.url, TOKEN, history_db="off", spec_cache="off")

            bad_argvs = [
                ["purge", "--config", str(cfg)],
                ["purge", "--config", str(cfg), "--number", "LUXU-254", "--path", "LTX/a.mp4"],
                ["purge", "--config", str(cfg), "--number", "LUXU-254", "--yes"],
                ["purge", "--config", str(cfg), "--number", "LUXU-254", "--yes", "--confirm-purge", "错"],
            ]
            ok = True
            for argv in bad_argvs:
                srv.reset_requests()
                rc, out, err, _ = invoke_cli(argv)
                if rc != 2 or ("--yes" in argv and PHRASE not in err) or srv.write_requests():
                    ok = False
            check(ok, "purge 缺/重定位参数与 --yes 确认短语错误均应退出 2 且零写入")

            for bad_path in ("../x", "/绝对", "\\绝对", "C:\\绝对", ".", "a/./b", "a/../b",
                             "LTX", "其他", "其他/FAM", ""):
                srv.reset_requests()
                rc, out, err, _ = invoke_cli([
                    "purge", "--config", str(cfg), "--path", bad_path,
                    "--yes", "--confirm-purge", PHRASE, "--json",
                ])
                check(rc == 2 and not srv.write_requests()
                      and f"{MAIN_DIR}/259LUXU-0254.mp4" in srv.snapshot_nodes(),
                      f"purge --path 非法/保护路径应退出 2 零写入: path={bad_path!r} rc={rc} err={err[:120]!r}")

            srv.reset_requests()
            rc, out, err, _ = invoke_cli([
                "purge", "--config", str(cfg), "--number", "LUXU-254",
                "--confirm-purge", PHRASE, "--json",
            ])
            prev = json.loads(out) if out.strip().startswith("{") else {}
            targets = {t.get("rel_path") for t in prev.get("targets") or []}
            dir_rels = {d.get("rel_path") for d in prev.get("target_dirs") or []}
            expected_targets = {
                f"{MAIN_REL}/259LUXU-0254.mp4",
                f"{MAIN_REL}/259LUXU-0254-C.srt",
                f"{MAIN_REL}/259LUXU-0254.nfo",
                f"{MAIN_REL}/cover.jpg",
                "LTX/LUXU-254.mp4",
            }
            run_dirs = [p for p in (base / "runs").iterdir() if p.is_dir() and p.name != "_summaries"]
            check(
                rc == 0 and prev.get("apply") is False and targets == expected_targets
                and prev.get("target_count") == 5 and prev.get("targets_bytes") == 1290
                and dir_rels == {MAIN_REL} and prev.get("removed_count") == 0
                and "警告：这是" not in out and WARN_LINE in err
                and "!" * 61 in err and not run_dirs and not srv.write_requests(),
                f"purge --number 预览 JSON/警告 stderr/不建运行目录异常: rc={rc} prev={prev} runs={run_dirs}",
            )

            srv.reset_requests()
            rc, out, err, _ = invoke_cli([
                "purge", "--config", str(cfg), "--number", "LUXU-254",
            ])
            check(
                rc == 0 and WARN_LINE in out and "OpenList" in out and "fs/remove" in out
                and "是否进入云盘回收站取决于云盘/OpenList 设置" in out
                and "请自行确认可恢复性" in out and "不执行永久删除" in out
                and "单次定向删除" in out and "不写入/不保留任何规则设置" in out
                and f'--yes --confirm-purge "{PHRASE}"' in out
                and "任务：purge（已整理目录定向删除）" in out and "仅预览，未做修改" in out
                and not srv.write_requests(),
                f"purge 文本预览警告三要素/确认提示/总结块异常: rc={rc} out={out[:1200]!r}",
            )

            # 目标为空：预览与执行均返回 0，不报错
            rc, out, err, _ = invoke_cli([
                "purge", "--config", str(cfg), "--number", "ZZZ-99999", "--json",
            ])
            empty_prev = json.loads(out) if out.strip().startswith("{") else {}
            srv.reset_requests()
            rc2, out2, err2, _ = invoke_cli([
                "purge", "--config", str(cfg), "--number", "ZZZ-99999",
                "--yes", "--confirm-purge", PHRASE, "--json",
            ])
            empty_apply = json.loads(out2) if out2.strip().startswith("{") else {}
            check(rc == 0 and empty_prev.get("target_count") == 0 and not empty_prev.get("errors")
                  and rc2 == 0 and empty_apply.get("target_count") == 0
                  and not empty_apply.get("errors") and not srv.write_requests(),
                  f"purge 未找到目标应幂等返回 0: rc={rc}/{rc2} err={err2[:200]!r}")


def _test_purge_apply_and_history(check: Any) -> None:
    with tempfile.TemporaryDirectory() as td, IsolatedHome(Path(td) / "home"):
        base = Path(td).resolve()
        hist = base / "history.sqlite3"
        _make_history(hist, [
            _hist_row("259LUXU-0254", f"{MAIN_DIR}/259LUXU-0254.mp4", 1000),
            # 不同 part 对应独立 identity_key，验证两条同号路径均可同步删除历史记录
            _hist_row("LUXU-254", f"{DEST}/LTX/LUXU-254.mp4", 200, part=2),
            _hist_row("ABP-146", f"{DEST}/LTX/ABP-146/ABP-146-标题.mp4", 300),
            _hist_row("GONE-001", f"{DEST}/LTX/GONE-001/already.mp4", 77),
        ])
        with FakeOpenListServer(files=_purge_files()) as srv:
            cfg = base / "config.json"
            out_json = base / "purge_result.json"
            write_test_config(cfg, base, srv.url, TOKEN, history_db=str(hist), spec_cache="off")

            srv.reset_requests()
            rc, out, err, _ = invoke_cli([
                "purge", "--config", str(cfg), "--number", "LUXU-254",
                "--yes", "--confirm-purge", PHRASE, "--out", str(out_json),
            ])
            saved = json.loads(out_json.read_text(encoding="utf-8")) if out_json.exists() else {}
            nodes = srv.snapshot_nodes()
            backups = list(base.glob("history.sqlite3.bak_purge_*.sqlite3"))
            run_dir = Path(saved.get("run_dir") or "")
            purge_json_path = run_dir / "purge.json"
            purge_saved = (
                json.loads(purge_json_path.read_text(encoding="utf-8"))
                if purge_json_path.exists() else {}
            )
            removes = srv.write_requests()
            check(
                rc == 0 and saved.get("apply") is True and saved.get("removed_count") == 5
                and saved.get("removed_bytes") == 1290 and saved.get("removed_folder_count") == 1
                and saved.get("failed_count") == 0 and saved.get("skipped_count") == 0
                and saved.get("history_enabled") is True and saved.get("history_removed_count") == 2
                and saved.get("history_backup") and Path(saved["history_backup"]).exists()
                and len(backups) == 1 and run_dir.is_dir() and purge_json_path.exists()
                and purge_saved.get("removed_count") == 5
                and (run_dir / "summary.json").exists() and (run_dir / "summary.md").exists()
                and WARN_LINE in out and "任务：purge（已整理目录定向删除）" in out
                and "已保存结果 JSON：" in out
                and f"{MAIN_DIR}" not in nodes
                and f"{DEST}/LTX/LUXU-254.mp4" not in nodes
                and f"{MAIN_DIR}/cover.jpg" not in nodes
                and f"{DEST}/LTX" in nodes and f"{DEST}/其他" in nodes
                and f"{DEST}/其他/259LUXU" in nodes and f"{DEST}/其他/FAM" in nodes
                and f"{DEST}/其他/259LUXU/259LUXU-9999/keep.mp4" in nodes
                and f"{DEST}/LTX/ABP-146/ABP-146-标题.mp4" in nodes
                and _hist_numbers(hist) == {"ABP-146", "GONE-001"}
                and len(removes) == 6 and all(r["path"] == "/api/fs/remove" for r in removes),
                f"purge --number 执行/备份/事务删库/产物异常: rc={rc} saved={saved} "
                f"backups={len(backups)} writes={len(removes)} keys={_hist_numbers(hist)} out={out[-500:]!r}",
            )

            # 幂等再跑一次：无匹配目标返回 0 且零云盘写请求
            srv.reset_requests()
            rc, out, err, _ = invoke_cli([
                "purge", "--config", str(cfg), "--number", "LUXU-254",
                "--yes", "--confirm-purge", PHRASE, "--json",
            ])
            again = json.loads(out) if out.strip().startswith("{") else {}
            check(rc == 0 and again.get("removed_count") == 0 and "already_absent" in again
                  and not again.get("errors") and not srv.write_requests(),
                  f"purge --number 二次幂等应退出 0 且零写入: rc={rc} doc={again}")

            # --path 单文件删除：同目录其他文件与目录保留，历史库只删对应行；stdout 纯 JSON
            srv.reset_requests()
            rc, out, err, _ = invoke_cli([
                "purge", "--config", str(cfg), "--path", "LTX\\FILEDIR//target.mp4",
                "--yes", "--confirm-purge", PHRASE, "--json",
            ])
            one = json.loads(out) if out.strip().startswith("{") else {}
            nodes = srv.snapshot_nodes()
            check(
                rc == 0 and out.lstrip().startswith("{") and "任务总结报告" not in out
                and one.get("removed_count") == 1 and one.get("removed_folder_count") == 0
                and one.get("history_removed_count") == 0  # target.mp4 无对应历史行，其余行保留
                and f"{DEST}/LTX/FILEDIR/target.mp4" not in nodes
                and f"{DEST}/LTX/FILEDIR/keep.mp4" in nodes and f"{DEST}/LTX/FILEDIR" in nodes
                and all(r["path"] == "/api/fs/remove" for r in srv.write_requests()),
                f"purge --path 单文件删除异常: rc={rc} doc={one} out={out[:200]!r}",
            )

            # --path 不存在目标：already_absent，仍同步删除对应历史库记录
            srv.reset_requests()
            rc, out, err, _ = invoke_cli([
                "purge", "--config", str(cfg), "--path", "LTX/GONE-001/already.mp4",
                "--yes", "--confirm-purge", PHRASE, "--json",
            ])
            absent_doc = json.loads(out) if out.strip().startswith("{") else {}
            check(rc == 0 and absent_doc.get("target_count") == 0
                  and absent_doc.get("already_absent_count") == 1
                  and absent_doc.get("history_removed_count") == 1
                  and _hist_numbers(hist) == {"ABP-146"}
                  and not srv.write_requests(),
                  f"purge --path already_absent 同步删历史异常: rc={rc} doc={absent_doc}")

            # --path 目录递归删除：含嵌套子目录，深到浅回收，历史行仅删对应视频
            _make_history(hist, [
                _hist_row("LUXU-254", f"{DEST}/LTX/DIR1/sub/a.mp4", 44),
                _hist_row("ABP-146", f"{DEST}/LTX/ABP-146/ABP-146-标题.mp4", 300),
            ])
            rc, out, err, _ = invoke_cli([
                "purge", "--config", str(cfg), "--path", "LTX/DIR1",
                "--yes", "--confirm-purge", PHRASE, "--json",
            ])
            ddoc = json.loads(out) if out.strip().startswith("{") else {}
            nodes = srv.snapshot_nodes()
            check(
                rc == 0 and ddoc.get("removed_count") == 3 and ddoc.get("removed_folder_count") == 2
                and ddoc.get("history_removed_count") == 1
                and not any(k.startswith(f"{DEST}/LTX/DIR1") for k in nodes)
                and f"{DEST}/LTX" in nodes and f"{DEST}/LTX/FILEDIR/keep.mp4" in nodes
                and _hist_numbers(hist) == {"ABP-146"},
                f"purge --path 目录递归删除异常: rc={rc} doc={ddoc} keys={_hist_numbers(hist)}",
            )

            # 尺寸变化跳过：复用 --path 目标，服务端第二次列目录改大小 → skipped size_changed
            change_target = f"{DEST}/LTX/FILEDIR/keep.mp4"
            _make_history(hist, [_hist_row("CHG-001", change_target, 111)])
            list_calls = {"n": 0}

            def _mutate_on_recheck(path: str, body: dict) -> Any:
                if path == "/api/fs/list" and body.get("path") == f"{DEST}/LTX/FILEDIR":
                    list_calls["n"] += 1
                    if list_calls["n"] >= 2:
                        items = [
                            {"name": "keep.mp4", "is_dir": False, "size": 999},
                            {"name": "target.mp4", "is_dir": False, "size": 222},
                        ]
                        return 200, {"code": 200, "message": "success",
                                     "data": {"content": items, "total": len(items)}}
                return None

            # 先重新放入目标文件，确保路径目标在扫描时存在
            with srv.lock:
                srv.nodes[change_target] = 111
            setattr(srv, "fail_hook", _mutate_on_recheck)
            srv.reset_requests()
            try:
                rc, out, err, _ = invoke_cli([
                    "purge", "--config", str(cfg), "--path", "LTX/FILEDIR/keep.mp4",
                    "--yes", "--confirm-purge", PHRASE, "--json",
                ])
            finally:
                setattr(srv, "fail_hook", None)
            chg_doc = json.loads(out) if out.strip().startswith("{") else {}
            check(
                rc == 0 and chg_doc.get("skipped_count") == 1
                and chg_doc["skipped"][0].get("reason") == "size_changed"
                and chg_doc.get("removed_count") == 0 and srv.snapshot_nodes().get(change_target) == 111
                and "CHG-001" in _hist_numbers(hist),
                f"purge 尺寸变化应跳过并保留历史记录: rc={rc} doc={chg_doc}",
            )

        # 备份失败：历史库路径指向目录导致快照失败 → 中止删除、errors 非空、退出 1
        hist_dir = base / "not_a_db.sqlite3"
        hist_dir.mkdir()
        with FakeOpenListServer(files=_purge_files()) as srv2:
            cfg_bad_hist = base / "cfg_bad_hist.json"
            write_test_config(cfg_bad_hist, base, srv2.url, TOKEN,
                              history_db=str(hist_dir), spec_cache="off")
            srv2.reset_requests()
            rc, out, err, _ = invoke_cli([
                "purge", "--config", str(cfg_bad_hist), "--number", "LUXU-254",
                "--yes", "--confirm-purge", PHRASE, "--json",
            ])
            bdoc = json.loads(out) if out.strip().startswith("{") else {}
            check(rc == 1 and bdoc.get("removed_count") == 0 and bdoc.get("errors")
                  and TOKEN not in out and not srv2.write_requests()
                  and f"{MAIN_DIR}/259LUXU-0254.mp4" in srv2.snapshot_nodes(),
                  f"purge 历史库备份失败应中止零删除: rc={rc} doc={bdoc}")

            # --json --privacy 脱敏 + --out 落盘（完整本地明细，stdout 无任何文件名/路径/token）
            out_priv = base / "priv_out.json"
            rc, out, err, _ = invoke_cli([
                "purge", "--config", str(cfg_bad_hist), "--number", "LUXU-254",
                "--json", "--privacy", "--out", str(out_priv),
            ])
            pdoc = json.loads(out) if out.strip().startswith("{") else {}
            pblob = json.dumps(pdoc, ensure_ascii=False)
            check(
                rc == 0 and out.lstrip().startswith("{") and WARN_LINE in err
                and "任务总结报告" not in out and out_priv.exists()
                and "259LUXU-0254" not in pblob and "cover.jpg" not in pblob
                and "/盘" not in pblob and TOKEN not in pblob
                and "path_rel" not in pblob and "dest_root" not in pblob
                and pdoc.get("target_count") == 5,
                f"purge --json --privacy 泄露或 --out 缺失: rc={rc} out={out[:500]!r}",
            )

            rc, out, err, _ = invoke_cli([
                "purge", "--config", str(cfg_bad_hist), "--number", "LUXU-254", "--privacy",
            ])
            check(rc == 0 and "/盘" not in out and "259LUXU-0254" not in out and "cover.jpg" not in out
                  and WARN_LINE in out,
                  f"purge --privacy 文本错误/列表泄露: rc={rc} out={out[:500]!r}")

    check(scrub_secrets(f"token={TOKEN}", secrets=[TOKEN]).find(TOKEN) == -1, "令牌脱敏辅助自检")


def _run_purge_find_test(check: Any) -> None:
    old_wait = RateLimiter.wait
    setattr(RateLimiter, "wait", lambda self: None)
    try:
        _test_number_keys(check)
        _test_find_cli(check)
        _test_purge_validation_and_preview(check)
        _test_purge_apply_and_history(check)
    finally:
        setattr(RateLimiter, "wait", old_wait)
