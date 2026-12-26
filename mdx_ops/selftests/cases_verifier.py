"""离线自测：verifier 巡检/已整理目录低体积视频单次清理 + CLI audit/prune-small 端到端。"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from .. import verifier as verifier_mod
from ..config import Config
from ..history import HistoryDB
from ..verifier import audit_ltx, prune_small_ltx
from .cli_support import IsolatedHome, invoke_cli, write_test_config
from .fake_openlist import READ_PATHS, FakeOpenListServer
from .support import _MockClient

GIB = 1024 ** 3
TOKEN = "AUDIT_CLI_SECRET_TOKEN_912"
CONFIRM = "确认清理已整理目录"


@contextlib.contextmanager
def _no_sleep():
    original = verifier_mod.time

    class Proxy:
        sleeps: list[float] = []

        def sleep(self, sec):
            Proxy.sleeps.append(float(sec))

        def __getattr__(self, name):
            return getattr(original, name)

    Proxy.sleeps = []
    verifier_mod.time = Proxy()
    try:
        yield Proxy.sleeps
    finally:
        verifier_mod.time = original


def _cfg(**overrides) -> Config:
    params: dict[str, Any] = dict(
        source_root="/盘/待整理", dest_root="/盘/已整理", failed_root="",
        threshold_bytes=GIB, history_db="", spec_cache="", exclude_names=[],
        dir_settle_seconds=0.0, request_interval=0.1,
    )
    params.update(overrides)
    return Config(**params)


def _make_history(path: Path, records: list[dict]) -> None:
    db = HistoryDB(str(path), readonly=False)
    try:
        for rec in records:
            db.record_success(rec)
    finally:
        db.close()


def _hist_record(number: str, target_path: str, folder_rel: str, target_name: str) -> dict:
    return {
        "number": number, "extra": "", "part": None, "mosaic": "", "subtitle": False,
        "size": 100, "category": "其他", "target_path": target_path,
        "folder_rel": folder_rel, "target_name": target_name,
        "path": target_path, "name": target_name, "ext": ".mp4", "kind": "catalog",
        "attributes": {}, "resolution": None, "resolution_height": None,
    }


def _history_keys(path: Path) -> set[str]:
    conn = sqlite3.connect(str(path))
    try:
        return {r[0] for r in conn.execute("SELECT identity_key FROM organized_videos").fetchall()}
    finally:
        conn.close()


class _DeepMock(_MockClient):
    def list_all(self, path, refresh=True, per_page=1000):
        if path == "/盘/已整理/LTX/SMALL-001":
            return [{"name": "a.mp4", "is_dir": False, "size": 999}]
        if path == "/盘/已整理/LTX/MID-003":
            return None
        return super().list_all(path, refresh=refresh, per_page=per_page)


class _PruneTreeMock(_MockClient):
    """新语义 prune 场景树：分类根 + 其他/族/番号 多层、字幕、非视频、多视频目录。"""

    FILES = {
        "/盘/已整理/FC2/FC2-001/a.mp4": 100,
        "/盘/已整理/FC2/FC2-002/big.mp4": 2 * GIB,
        "/盘/已整理/国产/CN-001/b.mp4": 100,
        "/盘/已整理/LTX/LTX-001/c.mp4": 100,
        "/盘/已整理/LTX/LTX-001/c.srt": 10,
        "/盘/已整理/LTX/LTX-001/c.chs.srt": 11,
        "/盘/已整理/LTX/note.txt": 5,
        "/盘/已整理/破解/CR-001/d.mp4": 100,
        "/盘/已整理/破解/CR-001/other.txt": 5,
        "/盘/已整理/其他/FAM/FAM-001/e.mp4": 100,
        "/盘/已整理/其他/FAM/FAM-001/e.ass": 20,
        "/盘/已整理/其他/FAM/FAM-002/f.mp4": 100,
        "/盘/已整理/其他/FAM/FAM-002/cover.jpg": 5,
        "/盘/已整理/其他/MULTI/MULTI-001/m1.mp4": 100,
        "/盘/已整理/其他/MULTI/MULTI-001/m1.srt": 10,
        "/盘/已整理/其他/MULTI/MULTI-001/m1.chs.srt": 11,
        "/盘/已整理/其他/MULTI/MULTI-001/m2.mp4": 100,
        "/盘/已整理/其他/MULTI/MULTI-001/m2.srt": 12,
        "/盘/已整理/其他/MULTI/MULTI-001/m2.chs.srt": 13,
    }

    def __init__(self, cfg, history_path: str = "", remove_fail: list[str] | None = None):
        super().__init__(cfg, dict(self.FILES), remove_fail_names=remove_fail)
        self._history_path = history_path

    def list_all(self, path, refresh=True, per_page=1000):
        return super().list_all(path, refresh=refresh, per_page=per_page)


class _SkipCaseMock(_MockClient):
    """扫描后状态变化：视频变大/变小/消失，均应在复核时跳过且不删除。"""

    def __init__(self, cfg):
        super().__init__(cfg, {
            "/盘/已整理/LTX/GROW-001/v.mp4": 100,
            "/盘/已整理/LTX/CHG-002/v.mp4": 100,
            "/盘/已整理/LTX/MISS-003/v.mp4": 100,
        })
        self.listed: dict[str, int] = {}

    def list_all(self, path, refresh=True, per_page=1000):
        if path.startswith("/盘/已整理/LTX/") and path.count("/") == 4:
            self.listed[path] = self.listed.get(path, 0) + 1
            if self.listed[path] >= 2:
                if path.endswith("GROW-001"):
                    return [{"name": "v.mp4", "is_dir": False, "size": 2 * GIB}]
                if path.endswith("CHG-002"):
                    return [{"name": "v.mp4", "is_dir": False, "size": 50}]
                if path.endswith("MISS-003"):
                    return []
        return super().list_all(path, refresh=refresh, per_page=per_page)


def _run_verifier_test(check):
    files = {
        "/盘/已整理/LTX/SMALL-001/a.mp4": 100,
        "/盘/已整理/LTX/BIG-002/b.mp4": 2 * GIB,
        "/盘/已整理/LTX/MID-003/c.mp4": 3 * GIB,
        "/盘/已整理/LTX/EXACT-005/e.mp4": GIB,
        "/盘/已整理/LTX/EMPTY-004": None,
        "/盘/已整理/LTX/rootfile.txt": 10,
    }
    cfg = _cfg()
    client = _MockClient(cfg, files)
    res = audit_ltx(client, cfg, deep=False)
    check(res["folder_count"] == 5 and len(res["root_files"]) == 1
          and res["root_files"][0]["name"] == "rootfile.txt"
          and res["root_files"][0]["size"] == 10
          and res["total_bytes"] == GIB + 5 * GIB + 110,
          f"audit_ltx 计数/总量异常: {res}")
    check(res["size_buckets"] == {"<1G": 2, "1-2G": 1, "2-3G": 1, "3-5G": 1,
                                  "5-10G": 0, ">=10G": 0},
          f"体积分桶异常: {res['size_buckets']}")
    names_below = [x["name"] for x in res["below_threshold"]]
    check(names_below == ["EMPTY-004", "SMALL-001"]
          and res["below_threshold_count"] == 2,
          f"低于阈值应为严格小于且含空目录: {names_below}")
    check(res["min_folder_bytes"] == 0 and res["min_folder_GiB"] == 0.0
          and res["max_folder_GiB"] == 3.0 and res["avg_folder_GiB"] == 1.2,
          f"audit_ltx 极值/均值异常: {res}")
    check(res.get("deep_result") is None, "deep=False 不应返回 deep_result")

    empty = audit_ltx(_MockClient(cfg, {"/盘/已整理/other.txt": 1}), cfg, deep=False)
    check(empty["folder_count"] == 0 and empty["min_folder_bytes"] == 0
          and empty["max_folder_GiB"] == 0 and empty["avg_folder_GiB"] == 0
          and empty["below_threshold"] == []
          and all(v == 0 for v in empty["size_buckets"].values()),
          f"缺少 LTX 目录/空巡检结果异常: {empty}")

    deep = audit_ltx(_DeepMock(cfg, files), cfg, deep=True)
    dr = deep.get("deep_result") or {}
    probs = {p["folder"]: p for p in dr.get("problems", [])}
    check(dr.get("folders_checked") == 5
          and dr.get("empty_folders") == ["EMPTY-004"]
          and "MID-003" in probs and probs["MID-003"].get("issue") == "folder_unreadable"
          and "SMALL-001" in probs and probs["SMALL-001"].get("issue") == "aggregate_size_mismatch"
          and "BIG-002" not in probs and "EXACT-005" not in probs,
          f"deep 巡检问题列表异常: {dr}")

    # ---- 用途1：已整理目录低体积视频清理 ----
    pcfg = _cfg(history_db="off")
    # a) 预览：零写操作，完整候选/字幕/体积统计
    mock = _PruneTreeMock(pcfg)
    prev = prune_small_ltx(mock, pcfg, below_bytes=GIB, apply=False)
    cand_by_rel = {c["rel_path"]: c for c in prev["candidates"]}
    check(prev["apply"] is False and not mock.ops
          and prev["candidate_count"] == 8
          and prev["candidate_bytes"] == 800
          and prev["candidate_GiB"] == round(800 / GIB, 3)
          and prev["subtitle_candidate_count"] == 7
          and prev["removed"] == [] and prev["removed_subtitles"] == []
          and prev["removed_folders"] == [] and prev["failed"] == [] and prev["skipped"] == []
          and prev["history_enabled"] is False and prev["history_removed"] == [],
          f"prune-small 预览异常: candidates={prev['candidate_count']} bytes={prev['candidate_bytes']} "
          f"subs={prev.get('subtitle_candidate_count')} ops={mock.ops}")
    check(set(cand_by_rel) == {
        "FC2/FC2-001/a.mp4", "国产/CN-001/b.mp4", "LTX/LTX-001/c.mp4",
        "破解/CR-001/d.mp4", "其他/FAM/FAM-001/e.mp4", "其他/FAM/FAM-002/f.mp4",
        "其他/MULTI/MULTI-001/m1.mp4", "其他/MULTI/MULTI-001/m2.mp4",
    }
          and "FC2/FC2-002/big.mp4" not in cand_by_rel
          and "LTX/note.txt" not in cand_by_rel
          and "其他/FAM/FAM-002/cover.jpg" not in cand_by_rel,
          f"候选集合异常: {sorted(cand_by_rel)}")
    check({s["name"] for s in cand_by_rel["LTX/LTX-001/c.mp4"]["subtitles"]} == {"c.srt", "c.chs.srt"}
          and {s["name"] for s in cand_by_rel["其他/MULTI/MULTI-001/m1.mp4"]["subtitles"]}
          == {"m1.srt", "m1.chs.srt"}
          and {s["name"] for s in cand_by_rel["其他/MULTI/MULTI-001/m2.mp4"]["subtitles"]}
          == {"m2.srt", "m2.chs.srt"}
          and {s["name"] for s in cand_by_rel["其他/FAM/FAM-001/e.mp4"]["subtitles"]} == {"e.ass"},
          f"字幕归属异常: c={[s['name'] for s in cand_by_rel['LTX/LTX-001/c.mp4']['subtitles']]} "
          f"m1={[s['name'] for s in cand_by_rel['其他/MULTI/MULTI-001/m1.mp4']['subtitles']]}")

    # b) 执行（无历史库）：删除视频/字幕/可删空目录，保留分类根/其他<族>/非空目录/大文件
    with tempfile.TemporaryDirectory() as td:
        hist_path = Path(td) / "history.sqlite3"
        _make_history(hist_path, [
            _hist_record("AAA-001", "/盘/已整理/LTX/LTX-001/c.mp4", "LTX/LTX-001", "c.mp4"),
            _hist_record("BBB-002", "/旧根/其他/FAM/FAM-001/e.mp4", "其他/FAM/FAM-001", "e.mp4"),
            _hist_record("CCC-003", "/盘/已整理/FC2/FC2-002/big.mp4", "FC2/FC2-002", "big.mp4"),
            _hist_record("DDD-004", "/盘/已整理/其它/UNRELATED/x.mp4", "其它/UNRELATED", "x.mp4"),
        ])
        hcfg = _cfg(history_db=str(hist_path))
        mock2 = _PruneTreeMock(hcfg, history_path=str(hist_path))
        with _no_sleep():
            done = prune_small_ltx(mock2, hcfg, below_bytes=GIB, apply=True,
                                   history_db=str(hist_path))
        removed_rel = {r["rel_path"] for r in done["removed"]}
        subs_removed = {r["rel_path"] for r in done["removed_subtitles"]}
        folders_removed = {r["rel_path"] for r in done["removed_folders"]}
        check(done["apply"] is True and done["removed_count"] == 8
              and done["removed_bytes"] == 800
              and done["removed_subtitle_count"] == 7
              and done["failed"] == [] and done["skipped"] == []
              and removed_rel == {
                  "FC2/FC2-001/a.mp4", "国产/CN-001/b.mp4", "LTX/LTX-001/c.mp4",
                  "破解/CR-001/d.mp4", "其他/FAM/FAM-001/e.mp4", "其他/FAM/FAM-002/f.mp4",
                  "其他/MULTI/MULTI-001/m1.mp4", "其他/MULTI/MULTI-001/m2.mp4",
              }
              and subs_removed == {
                  "LTX/LTX-001/c.srt", "LTX/LTX-001/c.chs.srt",
                  "其他/FAM/FAM-001/e.ass",
                  "其他/MULTI/MULTI-001/m1.srt", "其他/MULTI/MULTI-001/m1.chs.srt",
                  "其他/MULTI/MULTI-001/m2.srt", "其他/MULTI/MULTI-001/m2.chs.srt",
              },
              f"prune-small 执行结果异常: removed={done['removed_count']} "
              f"subs={done['removed_subtitle_count']} failed={done['failed']} skipped={done['skipped']}")
        check(folders_removed == {
            "FC2/FC2-001", "国产/CN-001", "LTX/LTX-001",
            "其他/FAM/FAM-001", "其他/MULTI/MULTI-001",
        },
              f"可删空目录异常（分类根/其他<族>/非空目录不得删）: {folders_removed}")
        nodes = mock2.nodes
        check("/盘/已整理/LTX/LTX-001/c.mp4" not in nodes
              and "/盘/已整理/LTX/LTX-001/c.srt" not in nodes
              and "/盘/已整理/其他/MULTI/MULTI-001/m1.mp4" not in nodes
              and "/盘/已整理/其他/MULTI/MULTI-001/m2.srt" not in nodes
              and "/盘/已整理/其他/FAM/FAM-002/f.mp4" not in nodes
              and "/盘/已整理/其他/FAM/FAM-002/cover.jpg" in nodes
              and "/盘/已整理/其他/MULTI/MULTI-001" not in nodes
              and "/盘/已整理/FC2/FC2-002/big.mp4" in nodes
              and "/盘/已整理/破解/CR-001/other.txt" in nodes
              and "/盘/已整理/LTX/note.txt" in nodes
              and "/盘/已整理/LTX/LTX-001" not in nodes
              and "/盘/已整理/FC2" in nodes and "/盘/已整理/国产" in nodes
              and "/盘/已整理/LTX" in nodes and "/盘/已整理/破解" in nodes
              and "/盘/已整理/其他" in nodes and "/盘/已整理/其他/FAM" in nodes
              and "/盘/已整理/其他/MULTI" in nodes
              and "/盘/已整理/其他/FAM/FAM-002" in nodes,
              f"执行后节点异常: {sorted(nodes)}")
        # 历史库：删除前备份、仅删实际删除视频匹配记录、保留其它记录
        check(done["history_enabled"] is True and done["history_backup"]
              and Path(done["history_backup"]).exists()
              and done["history_removed_count"] == 2
              and {r["identity_key"] for r in done["history_removed"]} == {"AAA-001||", "BBB-002||"}
              and _history_keys(hist_path) == {"CCC-003||", "DDD-004||"},
              f"历史库同步/备份异常: enabled={done['history_enabled']} backup={done['history_backup']} "
              f"removed={done['history_removed']} left={_history_keys(hist_path)}")

        # c) 历史库关闭/不存在：跳过并注明，不生成备份
        with tempfile.TemporaryDirectory() as td2:
            off_cfg = _cfg(history_db="off")
            mock3 = _PruneTreeMock(off_cfg)
            with _no_sleep():
                off_res = prune_small_ltx(mock3, off_cfg, below_bytes=GIB, apply=True,
                                          history_db="off")
            check(off_res["history_enabled"] is False and off_res["history_backup"] == ""
                  and off_res["history_removed"] == [] and off_res["history_skipped_reason"]
                  and off_res["removed_count"] == 8,
                  f"历史库 off 应跳过并注明: {off_res.get('history_skipped_reason')}")
            missing = Path(td2) / "no_such.sqlite3"
            mock4 = _PruneTreeMock(off_cfg)
            with _no_sleep():
                miss_res = prune_small_ltx(mock4, off_cfg, below_bytes=GIB, apply=True,
                                           history_db=str(missing))
            check(miss_res["history_enabled"] is False and miss_res["history_skipped_reason"]
                  and not missing.exists(),
                  f"历史库不存在应跳过且不创建文件: {miss_res.get('history_skipped_reason')}")

        # d) 历史库备份失败：中止整个执行（不删视频/字幕/目录）
        bad_dir = Path(td) / "db_is_dir"
        bad_dir.mkdir()
        bad_cfg = _cfg(history_db=str(bad_dir))
        mock5 = _PruneTreeMock(bad_cfg)
        with _no_sleep():
            bad_res = prune_small_ltx(mock5, bad_cfg, below_bytes=GIB, apply=True,
                                      history_db=str(bad_dir))
        check(bad_res["removed_count"] == 0 and bad_res["removed"] == []
              and bad_res["removed_subtitles"] == [] and bad_res["removed_folders"] == []
              and bad_res["errors"] and "备份失败" in bad_res["errors"][0]
              and not mock5.ops
              and "/盘/已整理/LTX/LTX-001/c.mp4" in mock5.nodes,
              f"历史库备份失败应中止清理: removed={bad_res['removed_count']} "
              f"ops={mock5.ops} errors={bad_res['errors']}")

        # e) 历史库删除事务失败：回滚保留记录并记 errors（视频删除已发生）
        tx_path = Path(td) / "tx_fail.sqlite3"
        _make_history(tx_path, [
            _hist_record("EEE-005", "/盘/已整理/LTX/TX-001/x.mp4", "LTX/TX-001", "x.mp4"),
        ])
        conn = sqlite3.connect(str(tx_path))
        conn.execute(
            "CREATE TRIGGER t_fail BEFORE DELETE ON organized_videos "
            "BEGIN SELECT RAISE(ABORT, 'boom_delete'); END"
        )
        conn.commit()
        conn.close()
        tx_cfg = _cfg(history_db=str(tx_path))
        tx_mock = _MockClient(tx_cfg, {"/盘/已整理/LTX/TX-001/x.mp4": 100})
        with _no_sleep():
            tx_res = prune_small_ltx(tx_mock, tx_cfg, below_bytes=GIB, apply=True,
                                     history_db=str(tx_path))
        check(tx_res["removed_count"] == 1 and tx_res["history_removed"] == []
              and tx_res["history_removed_count"] == 0
              and tx_res["history_enabled"] is True and tx_res["history_backup"]
              and any("历史库记录删除失败" in e for e in tx_res["errors"])
              and _history_keys(tx_path) == {"EEE-005||"},
              f"历史库删除失败应回滚并记录错误: removed={tx_res['removed_count']} "
              f"hist={tx_res['history_removed']} errors={tx_res['errors']} keys={_history_keys(tx_path)}")

        # f) 失败与跳过：视频删除失败保留字幕；回读仍存在记失败；扫描后状态变化记 skipped
        fail_cfg = _cfg(history_db="off")
        fail_mock = _MockClient(fail_cfg, {
            "/盘/已整理/LTX/FAIL-001/v.mp4": 100,
            "/盘/已整理/LTX/FAIL-001/v.srt": 10,
        }, remove_fail_names=["v.mp4"])
        with _no_sleep():
            fail_res = prune_small_ltx(fail_mock, fail_cfg, below_bytes=GIB, apply=True)
        check(fail_res["removed_count"] == 0 and fail_res["removed_subtitle_count"] == 0
              and fail_res["failed_count"] == 1 and fail_res["failed"][0]["kind"] == "video"
              and "/盘/已整理/LTX/FAIL-001/v.srt" in fail_mock.nodes
              and "/盘/已整理/LTX/FAIL-001/v.mp4" in fail_mock.nodes,
              f"视频删除失败应保留字幕并记 failed: {fail_res['failed']}")

        stuck_cfg = _cfg(history_db="off")
        stuck_mock = _MockClient(stuck_cfg, {"/盘/已整理/LTX/STUCK-002/s.mp4": 100})
        real_remove = stuck_mock.remove
        stuck_mock.remove = lambda dir_path, names: {}  # 服务端假成功但条目仍在
        with _no_sleep():
            stuck_res = prune_small_ltx(stuck_mock, stuck_cfg, below_bytes=GIB, apply=True)
        stuck_mock.remove = real_remove
        check(stuck_res["removed_count"] == 0 and stuck_res["failed_count"] == 1
              and stuck_res["failed"][0].get("error") == "remove_verify_failed"
              and "/盘/已整理/LTX/STUCK-002/s.mp4" in stuck_mock.nodes,
              f"回读仍存在应记 remove_verify_failed: {stuck_res['failed']}")

        skip_cfg = _cfg(history_db="off")
        skip_mock = _SkipCaseMock(skip_cfg)
        with _no_sleep():
            skip_res = prune_small_ltx(skip_mock, skip_cfg, below_bytes=GIB, apply=True)
        reasons = {s["rel_path"]: s["reason"] for s in skip_res["skipped"]}
        check(skip_res["removed_count"] == 0 and skip_res["failed_count"] == 0
              and reasons == {
                  "LTX/GROW-001/v.mp4": "recheck_size_not_below",
                  "LTX/CHG-002/v.mp4": "size_changed",
                  "LTX/MISS-003/v.mp4": "video_missing",
              }
              and "/盘/已整理/LTX/GROW-001/v.mp4" in skip_mock.nodes
              and "/盘/已整理/LTX/CHG-002/v.mp4" in skip_mock.nodes
              and "/盘/已整理/LTX/MISS-003/v.mp4" in skip_mock.nodes,
              f"跳过分类异常: {reasons} removed={skip_res['removed_count']} failed={skip_res['failed']}")


def _run_audit_prune_cli_test(check):
    with tempfile.TemporaryDirectory() as td, IsolatedHome(Path(td) / "home"):
        base = Path(td).resolve()
        files = {
            "/盘/已整理/LTX/SMALL-001/a.mp4": 100,
            "/盘/已整理/LTX/BIG-002/b.mp4": 2 * GIB,
            "/盘/已整理/LTX/root.txt": 10,
            "/盘/已整理/FC2/FC2-001/f.mp4": 100,
            "/盘/已整理/FC2/FC2-002/big.mp4": 2 * GIB,
            "/盘/已整理/国产/CN-001/c.mp4": 100,
            "/盘/已整理/国产/CN-001/c.srt": 10,
            "/盘/已整理/破解/CR-001/d.mp4": 100,
            "/盘/已整理/破解/CR-001/keep.nfo": 5,
            "/盘/已整理/其他/FAM/FAM-001/e.mp4": 100,
            "/盘/已整理/其他/FAM/FAM-001/e.ass": 10,
            "/盘/已整理/其他/MULTI/MULTI-001/m1.mp4": 100,
            "/盘/已整理/其他/MULTI/MULTI-001/m1.srt": 10,
            "/盘/已整理/其他/MULTI/MULTI-001/m2.mp4": 100,
            "/盘/已整理/其他/MULTI/MULTI-001/m2.srt": 10,
        }
        with FakeOpenListServer(files=files, dirs=["/盘/已整理/LTX/EMPTY-003"]) as srv:
            cfg = base / "config.json"
            write_test_config(cfg, base, srv.url, TOKEN, threshold_bytes=GIB,
                              history_db="off", spec_cache="off")

            # audit 语义保持不变（只统计 LTX 根下目录）
            rc, out, err, _ = invoke_cli(["audit", "--config", str(cfg), "--json"])
            doc = json.loads(out) if rc == 0 else {}
            check(rc == 0 and doc.get("folder_count") == 3
                  and doc.get("below_threshold_count") == 2
                  and doc.get("root_files") == [{"name": "root.txt", "size": 10,
                                                 "modified": "2026-01-02T03:04:05.000000+08:00"}]
                  and doc.get("deep_result") is None,
                  f"audit --json 异常: rc={rc} err={err[:200]!r} doc={doc}")
            check(not srv.write_requests() and all(p in READ_PATHS for p in srv.request_paths()),
                  f"audit 必须只读: {srv.request_paths()}")
            check(TOKEN not in out, "audit --json 不得泄露 token")

            out_file = base / "audit_deep.json"
            rc, out, err, _ = invoke_cli([
                "audit", "--config", str(cfg), "--deep", "--json", "--out", str(out_file),
            ])
            deep_doc = json.loads(out) if rc == 0 else {}
            check(rc == 0 and out_file.exists()
                  and deep_doc.get("deep_result", {}).get("folders_checked") == 3
                  and deep_doc["deep_result"].get("empty_folders") == ["EMPTY-003"],
                  f"audit --deep --json --out 异常: rc={rc} doc={deep_doc} err={err[:200]!r}")
            check(json.loads(out_file.read_text(encoding="utf-8")) == deep_doc,
                  "--out 文件内容应与 stdout JSON 一致")

            rc, out, err, _ = invoke_cli(["audit", "--config", str(cfg), "--deep"])
            check(rc == 0 and "体积分布" in out and "深度巡检" in out
                  and "目标根散放文件" in out and "低于阈值明细预览" in out
                  and "EMPTY-003" in out and "root.txt" in out,
                  f"audit 文本输出异常: rc={rc} out={out[:400]!r}")

            rc, out, err, _ = invoke_cli(["audit", "--config", str(cfg), "--deep", "--json", "--privacy"])
            check(rc == 0 and "SMALL-001" not in out and "BIG-002" not in out
                  and "root.txt" not in out and "/盘" not in out and TOKEN not in out,
                  f"audit --privacy --json 泄露敏感信息: {out[:400]!r}")
            priv_doc = json.loads(out) if rc == 0 else {}
            check(priv_doc.get("deep_result", {}).get("problems") == {"count": 0}
                  and priv_doc.get("root_files") == {"count": 1},
                  f"audit --privacy --json 结构异常: {priv_doc}")

            # prune-small 参数校验
            rc, out, err, _ = invoke_cli(["prune-small", "--config", str(cfg)])
            check(rc == 2 and "配置错误" in err and "--below-gib" in err and "显式指定" in err,
                  f"prune-small 缺 --below-gib 应返回 2: rc={rc} err={err!r}")
            rc, out, err, _ = invoke_cli(["prune-small", "--config", str(cfg), "--below-gib", "0"])
            check(rc == 2 and "配置错误" in err, f"prune-small --below-gib 0 应返回 2: rc={rc} err={err!r}")

            # 预览（默认只读、零写入）
            srv.reset_requests()
            rc, out, err, _ = invoke_cli([
                "prune-small", "--config", str(cfg), "--below-gib", "1", "--json",
            ])
            prev = json.loads(out) if rc == 0 else {}
            check(rc == 0 and prev.get("apply") is False and prev.get("candidate_count") == 7
                  and prev.get("candidate_bytes") == 700
                  and prev.get("subtitle_candidate_count") == 4
                  and len(prev.get("candidates_preview") or []) == 7
                  and prev.get("removed") == [] and prev.get("history_enabled") is False
                  and not srv.write_requests()
                  and "/盘/已整理/LTX/SMALL-001/a.mp4" in srv.snapshot_nodes(),
                  f"prune-small 预览异常: rc={rc} cand={prev.get('candidate_count')} "
                  f"sub={prev.get('subtitle_candidate_count')} writes={srv.write_requests()}")

            # 文本预览：含醒目警告块与指定三句，保存 --out
            srv.reset_requests()
            rc, out, err, _ = invoke_cli([
                "prune-small", "--config", str(cfg), "--below-gib", "1", "--privacy",
                "--out", str(base / "prune_priv_preview.json"),
            ])
            check(rc == 0 and "警告：这是对已整理目录的删除操作，删除有风险，别拿一时圣贤当永久！！！" in out
                  and "视频及其外挂字幕会移入 123 云盘回收站" in out
                  and "本命令为单次清理，不写入/不保留任何阈值设置，不要当作永久规则" in out
                  and "仅预览，未做修改" in out
                  and "任务：prune-small（已整理目录低体积视频清理）" in out
                  and "SMALL-001" not in out and "MULTI" not in out and "/盘" not in out
                  and (base / "prune_priv_preview.json").exists()
                  and not srv.write_requests(),
                  f"prune-small 文本预览/警告/隐私异常: rc={rc} out={out[:600]!r}")

            # 隐私 JSON 预览脱敏覆盖新字段
            rc, out, err, _ = invoke_cli([
                "prune-small", "--config", str(cfg), "--below-gib", "1", "--privacy", "--json",
            ])
            priv_prev = json.loads(out) if rc == 0 else {}
            priv_blob = json.dumps(priv_prev, ensure_ascii=False)
            check(rc == 0 and priv_prev.get("candidate_count") == 7
                  and priv_prev.get("candidates_preview", [{}])[0].get("index") == 1
                  and "删除有风险，别拿一时圣贤当永久！！！" in err
                  and "SMALL-001" not in priv_blob and "MULTI" not in priv_blob
                  and "a.mp4" not in priv_blob and "srt" not in priv_blob
                  and "/盘" not in priv_blob and TOKEN not in priv_blob,
                  f"prune-small --privacy --json 泄露: {priv_blob[:500]}")
            rc, out, err, _ = invoke_cli([
                "prune-small", "--config", str(cfg), "--below-gib", "1", "--privacy", "--json",
            ])
            priv_prev2 = json.loads(out) if rc == 0 else {}
            check("candidates" in priv_prev2 and priv_prev2.get("history_backup") == ""
                  and priv_prev2.get("removed_folders") == [],
                  f"prune-small --privacy 新字段结构异常: {priv_prev2.get('history_backup')}")

            # 强确认：--yes 缺少/错误 --confirm-prune 一律拒绝且零改动；正确短语但无 --yes 只预览
            srv.reset_requests()
            rc, out, err, _ = invoke_cli([
                "prune-small", "--config", str(cfg), "--below-gib", "1", "--yes", "--json",
            ])
            check(rc == 2 and "配置错误" in err and CONFIRM in err and not srv.write_requests()
                  and "/盘/已整理/LTX/SMALL-001/a.mp4" in srv.snapshot_nodes(),
                  f"prune-small --yes 缺确认短语应拒绝且零改动: rc={rc} err={err[:200]!r} "
                  f"writes={srv.write_requests()}")
            rc, out, err, _ = invoke_cli([
                "prune-small", "--config", str(cfg), "--below-gib", "1", "--yes",
                "--confirm-prune", "错误短语", "--json",
            ])
            check(rc == 2 and "配置错误" in err and CONFIRM in err and not srv.write_requests()
                  and "/盘/已整理/LTX/SMALL-001/a.mp4" in srv.snapshot_nodes(),
                  f"prune-small --yes 短语错误应拒绝且零改动: rc={rc} err={err[:200]!r}")
            rc, out, err, _ = invoke_cli([
                "prune-small", "--config", str(cfg), "--below-gib", "1",
                "--confirm-prune", CONFIRM, "--json",
            ])
            prev_confirm = json.loads(out) if rc == 0 else {}
            check(rc == 0 and prev_confirm.get("apply") is False and not srv.write_requests()
                  and prev_confirm.get("removed_count") == 0
                  and "/盘/已整理/LTX/SMALL-001/a.mp4" in srv.snapshot_nodes(),
                  f"prune-small 正确短语但无 --yes 应只预览: rc={rc} err={err[:200]!r}")

            # 执行：--yes + 正确短语
            srv.reset_requests()
            rc, out, err, _ = invoke_cli([
                "prune-small", "--config", str(cfg), "--below-gib", "1", "--yes",
                "--confirm-prune", CONFIRM, "--json",
            ])
            done = json.loads(out) if rc == 0 else {}
            nodes = srv.snapshot_nodes()
            check(rc == 0 and done.get("apply") is True and done.get("removed_count") == 7
                  and done.get("removed_subtitle_count") == 4
                  and done.get("removed_folder_count") == 5
                  and done.get("failed_count") == 0 and done.get("skipped_count") == 0
                  and done.get("history_enabled") is False and done.get("history_skipped_reason")
                  and "/盘/已整理/LTX/SMALL-001/a.mp4" not in nodes
                  and "/盘/已整理/LTX/SMALL-001" not in nodes
                  and "/盘/已整理/FC2/FC2-001" not in nodes
                  and "/盘/已整理/国产/CN-001/c.srt" not in nodes
                  and "/盘/已整理/国产/CN-001" not in nodes
                  and "/盘/已整理/其他/FAM/FAM-001/e.ass" not in nodes
                  and "/盘/已整理/其他/MULTI/MULTI-001/m2.mp4" not in nodes
                  and "/盘/已整理/其他/MULTI/MULTI-001" not in nodes
                  and "/盘/已整理/FC2/FC2-002/big.mp4" in nodes
                  and "/盘/已整理/FC2" in nodes and "/盘/已整理/国产" in nodes
                  and "/盘/已整理/LTX" in nodes and "/盘/已整理/破解" in nodes
                  and "/盘/已整理/其他" in nodes and "/盘/已整理/其他/FAM" in nodes
                  and "/盘/已整理/其他/MULTI" in nodes
                  and "/盘/已整理/破解/CR-001/keep.nfo" in nodes
                  and "/盘/已整理/LTX/BIG-002/b.mp4" in nodes,
                  f"prune-small 执行异常: rc={rc} done={done} nodes={sorted(nodes)}")

            # 执行失败：服务端删除报错并回显 token -> rc 1、输出脱敏、隐私视图隐藏路径
            with srv.lock:
                srv.nodes["/盘/已整理/LTX/FAIL-009"] = None
                srv.nodes["/盘/已整理/LTX/FAIL-009/f.mp4"] = 50
            srv.fail_hook = lambda p, b: (
                200, {"code": 500, "message": f"remove failed token={TOKEN}", "data": None}
            ) if p == "/api/fs/remove" else None
            rc, out, err, _ = invoke_cli([
                "prune-small", "--config", str(cfg), "--below-gib", "1", "--yes",
                "--confirm-prune", CONFIRM, "--json",
            ])
            fail_doc = json.loads(out) if out.strip().startswith("{") else {}
            check(rc == 1 and fail_doc.get("failed_count", 0) >= 1 and TOKEN not in out
                  and "/盘/已整理/LTX/FAIL-009/f.mp4" in srv.snapshot_nodes(),
                  f"prune-small 删除失败应返回 1 且脱敏: rc={rc} out={out[:300]!r}")
            rc, out, err, _ = invoke_cli([
                "prune-small", "--config", str(cfg), "--below-gib", "1", "--yes",
                "--confirm-prune", CONFIRM, "--json", "--privacy",
            ])
            fail_priv = json.loads(out) if out.strip().startswith("{") else {}
            check(rc == 1 and "FAIL-009" not in out and "/盘" not in out and TOKEN not in out
                  and len(fail_priv.get("failed") or []) >= 1
                  and "详情已隐藏" in str(fail_priv.get("failed"))
                  and "FAIL-009" not in json.dumps(fail_priv, ensure_ascii=False),
                  f"prune-small --privacy 失败 JSON 泄露: rc={rc} out={out[:300]!r}")
            rc, out, err, _ = invoke_cli([
                "prune-small", "--config", str(cfg), "--below-gib", "1", "--yes",
                "--confirm-prune", CONFIRM, "--privacy",
            ])
            check(rc == 1 and "失败 #1：" in out and TOKEN not in out and "/盘" not in out
                  and "FAIL-009" not in out,
                  f"prune-small 隐私文本失败输出异常: rc={rc} out={out[:400]!r}")
            srv.fail_hook = None

        # 历史库启用场景：非 JSON 总结块字段、--out、备份、历史记录同步、不持久化阈值
        with tempfile.TemporaryDirectory() as tdh, IsolatedHome(Path(tdh) / "home"):
            base2 = Path(tdh).resolve()
            hist_path = base2 / "history.sqlite3"
            _make_history(hist_path, [
                _hist_record("ZZZ-001", "/盘/已整理/其他/FAM/FAM-001/e.mp4", "其他/FAM/FAM-001", "e.mp4"),
                _hist_record("ZZZ-002", "/盘/已整理/其他/FAM/FAM-002/keep.mp4", "其他/FAM/FAM-002", "keep.mp4"),
            ])
            with FakeOpenListServer(files={
                "/盘/已整理/其他/FAM/FAM-001/e.mp4": 100,
                "/盘/已整理/其他/FAM/FAM-001/e.ass": 10,
                "/盘/已整理/其他/FAM/FAM-002/big.mp4": 2 * GIB,
            }) as srv2:
                cfg2 = base2 / "config.json"
                write_test_config(cfg2, base2, srv2.url, TOKEN, threshold_bytes=0,
                                  history_db=str(hist_path), spec_cache="off")
                out_json = base2 / "prune_result.json"
                rc, out, err, _ = invoke_cli([
                    "prune-small", "--config", str(cfg2), "--below-gib", "1", "--yes",
                    "--confirm-prune", CONFIRM, "--out", str(out_json),
                ])
                check(rc == 0 and out_json.exists()
                      and "警告：这是对已整理目录的删除操作，删除有风险，别拿一时圣贤当永久！！！" in out
                      and "  - 阈值：" in out and "  - 候选视频：" in out
                      and "  - 已回收视频：" in out and "  - 已回收字幕：" in out
                      and "  - 已回收空目录：" in out and "  - 历史库删除：1" in out
                      and "  - 失败：0" in out and "  - 跳过：0" in out
                      and "备份：" in out
                      and (base2 / "config.json").exists(),
                      f"prune-small 总结块/--out/历史库输出异常: rc={rc} out={out[-900:]!r} err={err[:200]!r}")
                saved = json.loads(out_json.read_text(encoding="utf-8")) if out_json.exists() else {}
                backups = list(base2.glob("history.sqlite3.bak_prune_*"))
                check(saved.get("history_enabled") is True and saved.get("history_removed_count") == 1
                      and saved.get("history_backup") and Path(saved["history_backup"]).exists()
                      and len(backups) >= 1
                      and _history_keys(hist_path) == {"ZZZ-002||"}
                      and Config.load(str(cfg2), use_env=False).threshold_bytes == 0,
                      f"prune-small 历史库同步/备份/不持久化异常: saved={saved.get('history_removed')} "
                      f"backups={len(backups)} keys={_history_keys(hist_path)} "
                      f"thr={Config.load(str(cfg2), use_env=False).threshold_bytes}")
