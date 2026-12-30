"""离线自测套件入口：按主题模块组织，无网络、无云盘写入。"""
from __future__ import annotations

import os
from pathlib import Path


def _selftest_isolation_ok(home: Path) -> bool:
    """校验自测入口隔离已生效：HOME 与 config 默认路径常量均指向临时目录。"""
    from .. import config as config_module
    from .isolation import home_default_constants

    expected = home_default_constants(home)
    try:
        home_ok = Path.home().resolve() == home.resolve()
    except OSError:
        home_ok = False
    cleared = not any(os.environ.get(k) for k in (
        "MDX_TOOL_CONFIG", "FH_TOOL_CONFIG", "LTX_TOOL_CONFIG",
        "OPENLIST_URL", "OPENLIST_TOKEN", "MDX_PRIVACY",
        "TGTODRIVE_BASE_URL", "TGTODRIVE_TOKEN", "TGTODRIVE_GROUP_ID",
        "TGTODRIVE_STRM_SYNC",
    ))
    return (home_ok and os.environ.get("HOME") == str(home) and cleared
            and all(getattr(config_module, k, None) == v for k, v in expected.items()))


def run_selftest() -> int:
    from .isolation import isolated_selftest_env

    with isolated_selftest_env() as home:
        return _run_selftest_in(home)


def _run_selftest_in(home: Path) -> int:
    from .cases_cli_e2e import _run_cli_e2e_test, _run_sigterm_handler_test
    from .cases_config_disabled import _run_config_disabled_paths_test
    from .cases_config_edge import _run_config_edge_test, _run_removed_ltx_source_folders_test
    from .cases_domestic import _run_domestic_nfo_test
    from .cases_executor import (
        _run_cleanup_carried_aux_test,
        _run_cleanup_failure_report_test,
        _run_failed_moves_mock_test,
        _run_final_verify_replacement_guard_test,
        _run_final_verify_size_lag_test,
        _run_folder_rule_isolation_test,
        _run_folder_rule_keep_test,
        _run_history_executor_test,
        _run_mkdir_idempotency_and_concurrency_test,
        _run_mock_executor_test,
        _run_replacement_mock_test,
        _run_split_root_mock_test,
        _run_subtitle_aux_test,
        _run_subtitle_carryover_test,
    )
    from .cases_history_extra import _run_history_cli_test, _run_history_extra_test
    from .cases_local_mode import _run_local_mode_test
    from .cases_locking_scanner import _run_locking_test, _run_scanner_test
    from .cases_naming import _run_naming_cases_test
    from .cases_number_normalize import _run_number_normalize_test
    from .cases_openlist_http import _run_openlist_http_test
    from .cases_plan import _run_path_category_plan_test
    from .cases_privacy import (
        _run_config_encryption_test,
        _run_config_init_encryption_test,
        _run_exec_report_consistency_test,
        _run_privacy_mode_test,
        _run_secret_store_test,
        _run_stability_contracts_test,
        _run_token_security_test,
    )
    from .cases_probe import _run_ffprobe_resolution_test, _run_spec_probe_test
    from .cases_probe_reasons import _run_probe_reasons_test
    from .cases_purge_find import _run_purge_find_test
    from .cases_rebuild_snapshot import _run_rebuild_snapshot_test
    from .cases_redirect_safety import _run_redirect_safety_test
    from .cases_repair import _run_repair_cli_test, _run_repair_test
    from .cases_rules import (
        _run_folder_rule_for_dir_test,
        _run_folder_version_rules_test,
        _run_history_db_test,
        _run_priority_rules_test,
        _run_retry_log_test,
    )
    from .cases_task_summary import _run_task_summary_test
    from .cases_tgto_sync import _run_tgto_sync_test
    from .cases_threshold import _run_threshold_cli_test, _run_threshold_plan_test
    from .cases_verifier import _run_audit_prune_cli_test, _run_verifier_test
    from .cases_workflow import (
        _run_config_lock_and_history_change_test,
        _run_failed_in_place_test,
        _run_history_rebuild_test,
        _run_marked_failed_move_resume_test,
        _run_marked_failed_protocol_test,
        _run_organize_and_retention_test,
        _run_unparsed_video_failed_move_test,
    )

    failed = 0
    total = 0
    _cur = [""]

    def check(cond, msg):
        nonlocal failed, total
        total += 1
        if not cond:
            failed += 1
            print(f"[FAIL][{_cur[0]}] {msg}")

    def _run_selftest_entry_isolation_check(c):
        c(_selftest_isolation_ok(home), "自测入口隔离未生效：HOME/默认路径常量未指向临时目录")

    tests = (
        _run_selftest_entry_isolation_check,
        _run_naming_cases_test,
        _run_domestic_nfo_test,
        _run_path_category_plan_test,
        _run_mock_executor_test,
        _run_split_root_mock_test,
        _run_mkdir_idempotency_and_concurrency_test,
        _run_cleanup_failure_report_test,
        _run_cleanup_carried_aux_test,
        _run_priority_rules_test,
        _run_folder_version_rules_test,
        _run_folder_rule_for_dir_test,
        _run_folder_rule_isolation_test,
        _run_folder_rule_keep_test,
        _run_privacy_mode_test,
        _run_exec_report_consistency_test,
        _run_stability_contracts_test,
        _run_subtitle_aux_test,
        _run_replacement_mock_test,
        _run_subtitle_carryover_test,
        _run_history_db_test,
        _run_retry_log_test,
        _run_history_executor_test,
        _run_spec_probe_test,
        _run_ffprobe_resolution_test,
        _run_probe_reasons_test,
        _run_failed_moves_mock_test,
        _run_final_verify_size_lag_test,
        _run_final_verify_replacement_guard_test,
        _run_config_lock_and_history_change_test,
        _run_failed_in_place_test,
        _run_unparsed_video_failed_move_test,
        _run_marked_failed_protocol_test,
        _run_marked_failed_move_resume_test,
        _run_organize_and_retention_test,
        _run_history_rebuild_test,
        _run_rebuild_snapshot_test,
        _run_token_security_test,
        _run_secret_store_test,
        _run_config_encryption_test,
        _run_config_init_encryption_test,
        _run_openlist_http_test,
        _run_redirect_safety_test,
        _run_cli_e2e_test,
        _run_sigterm_handler_test,
        _run_verifier_test,
        _run_audit_prune_cli_test,
        _run_purge_find_test,
        _run_number_normalize_test,
        _run_repair_test,
        _run_repair_cli_test,
        _run_locking_test,
        _run_scanner_test,
        _run_config_edge_test,
        _run_removed_ltx_source_folders_test,
        _run_history_extra_test,
        _run_history_cli_test,
        _run_config_disabled_paths_test,
        _run_tgto_sync_test,
        _run_threshold_plan_test,
        _run_threshold_cli_test,
        _run_task_summary_test,
        _run_local_mode_test,
    )
    from .. import config as _config_module

    # 旧用例以极小占位字节数（如 400）模拟视频相对大小；固定 50 MiB 广告剔除专项用例
    # 使用真实 50 MiB 常量，其余旧用例在测试夹具内临时将该常量基准关闭为 0（不改配置、不改生产代码），
    # 以保持其原有的相对大小/同号择优/阈值可选等断言；广告剔除规则由专项用例完整覆盖。
    _real_ad_tests = {
        "_run_threshold_plan_test",
        "_run_threshold_cli_test",
        "_run_verifier_test",
        "_run_audit_prune_cli_test",
        "_run_number_normalize_test",
    }
    _real_ad_value = _config_module.AD_VIDEO_MAX_BYTES
    for test in tests:
        _cur[0] = getattr(test, "__name__", str(test))
        try:
            if _cur[0] in _real_ad_tests:
                test(check)
            else:
                _old_ad = _config_module.AD_VIDEO_MAX_BYTES
                _config_module.AD_VIDEO_MAX_BYTES = 0
                try:
                    test(check)
                finally:
                    _config_module.AD_VIDEO_MAX_BYTES = _old_ad
        except Exception as exc:
            import traceback
            failed += 1
            total += 1
            print(f"[FAIL] {_cur[0]} 异常: {exc!r}")
            traceback.print_exc()
    _config_module.AD_VIDEO_MAX_BYTES = _real_ad_value

    if failed:
        print(f"自测失败：{failed}/{total}")
        return 1
    print(f"自测通过：{total}/{total}（命名、分类、路径安全、计划、规格探测、Mock 执行、HTTP/CLI 端到端）")
    return 0
