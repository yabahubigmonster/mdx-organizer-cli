# MDx整理工具

版本：**1.9.1-beta.1**（预览版）

本地 Python 命令行整理工具，同时以 Agent 技能包（`mdx-organizer`）分发：通过 OpenList HTTP API 识别云盘视频番号、去重并归档。每条命令执行一遍就退出——不常驻后台、不需要另装数据库服务，只用设备自带的 Python 3.10+ 标准库和随包内置的 `ffprobe`。

文档导航：日常用法看本页；完整规则见 [`docs/整理流程规范.md`](docs/整理流程规范.md)；「文件夹 → 版本」规则与整理后保留文件夹的用法见 [`docs/文件夹版本规则说明.md`](docs/文件夹版本规则说明.md)；每次命令结束自动输出的「任务总结报告」与 agent 汇报硬规则见 [`docs/任务总结报告规范.md`](docs/任务总结报告规范.md)；配置字段、令牌安全、TgtoDrive 钩子、扫描快照与开发维护细节见 [`docs/维护与安全参考.md`](docs/维护与安全参考.md)。

## 三步上手

**1. 准备三个目录**

先在云盘里手动创建待整理目录、已整理目录（以及可选的识别失败目录），再把完整路径明确告诉工具。工具不会创建根目录，也不会套用默认目录。

**2. 首次配置并体检**

```powershell
python mdx_tool.py config-init   # 交互式：OpenList 地址、令牌（输入不回显）、source_root / dest_root / failed_root
python mdx_tool.py doctor        # 浅层体检：配置、OpenList 连通性、ffprobe、三个根目录是否存在
```

`source_root`、`dest_root` 必填，`failed_root` 可留空（留空时识别失败视频原地加原因前缀保留，报告持续提醒）。三个目录两两不得相同或嵌套；写入后即锁定。

**3. 日常整理**

```powershell
python mdx_tool.py organize
```

`organize` 一次完成轻量预检 → 只读计划 → 执行 → 写后回读 → 最终统一报告；等价于先 `plan` 只读预览、确认后再 `apply "<run_dir>/plan.json" --yes`，日常不必手动分两步。

整理完看这几处：

- 已整理目录：归档成功的视频按分类落在 `dest_root` 下；
- 识别失败：带 `[失败-原因] ` 前缀的文件（配置了 `failed_root` 则迁入该目录，否则留在原地）；
- 本次报告：`runs/<时间戳>/report.md`（`organize` 结束时也会输出最终报告）；
- 任务总结：任务类命令（`organize`/`plan`/`apply`/`repair`/`doctor`/`audit`/`prune-small`/`history-import`/`history-rebuild`）结束都会在 stdout 末尾输出固定格式的【任务总结报告】块（`--json` 模式不打印块），并写同目录的 `summary.json` / `summary.md`（无自带运行目录的命令写到 `<runs_dir>/_summaries/`，仅保留最近 100 个文件）；轻量命令（`status`/`history`/`parse`/`privacy`/`folder-rule`/`config-*`/`tgto-groups`）成功时不输出块也不写摘要，失败时照常输出，详见 [`docs/任务总结报告规范.md`](docs/任务总结报告规范.md)；
- 历史库：`python mdx_tool.py history` 查看已归档记录。

## 它怎么工作

扫描待整理目录 → 识别番号、版本与分类 → 按标准命名改名、移动、去重择优（较差或重复项移入云盘回收站）→ 用 `ffprobe` 探测分辨率与内封中文字幕 → 写后回读复核 → 写本地历史库并出最终报告。完整规则见流程规范。

## 常用命令速查

| 命令 | 用途 |
| --- | --- |
| `config-init` | 首次配置向导（必填 `source_root` / `dest_root`，`failed_root` 可选，令牌交互输入不回显） |
| `doctor` | 浅层只读体检：配置、OpenList、ffprobe、三个根目录 |
| `organize` | 日常一条龙整理（默认入口）；可选 `--below-gib FLOAT` 本次覆盖可选低阈值（不写配置） |
| `plan` | 只读预览，生成 `runs/<时间戳>/plan.json` 等计划文件；可选 `--below-gib FLOAT` 本次覆盖可选低阈值（不写配置） |
| `apply` | 按计划执行写操作，需加 `--yes`，可断点续跑；若计划用了单次 `--below-gib`，须传相同 `--below-gib` 通过绑定校验 |
| `repair` | 已整理目录按当前命名规则原地归一（默认预览，`--yes --run-dir <目录>` 才执行） |
| `prune-small` | 用途 1：单次清理已整理目录 `dest_root` 内低于 `--below-gib` 的视频及其外挂字幕/空目录（破坏性；警告含「删除有风险，别拿一时圣贤当永久！！！」；默认只预览、零写入；`--yes --confirm-prune 确认清理已整理目录` 才执行；单次操作、不持久化阈值；执行前备份历史库并同步删除对应记录） |
| `status` | 查看某次运行目录的执行进度 |
| `history` | 只读查看本地历史库 |
| `history-rebuild` | 手动限速只读扫描 `dest_root` 重建历史库（默认只预览） |
| `history-rebuild --yes --from-rows <快照>` | 用已保存的扫描快照直接写库，不重扫、不访问云盘 |
| `parse` | 离线解析文件名，查看分类与目标名 |
| `privacy` | 开启/关闭持久隐私模式（只影响输出） |
| `folder-rule` | 管理"文件夹 → 版本"规则（`list` / `add` / `remove`；版本强制覆盖指定文件夹及其全部子目录内的文件，整理后仅指定的文件夹本身保留不删除、其空子文件夹按普通空目录清理；规则按相对路径隔离、不误伤同名嵌套目录，详见使用说明） |
| `tgto-groups` | 只读查询 TgtoDrive 手动同步组（用于选择 `tgto_group_id`；不建组不改组）（过渡功能，已冻结，后续由 TgtoDrive 守卫插件替代） |
| `config-tgto` | 非交互更新 TgtoDrive 钩子配置（开关/地址/令牌/同步组 ID；不改 OpenList 令牌与目录）（过渡功能，已冻结，后续由 TgtoDrive 守卫插件替代） |
| `config-threshold` | 持久设置/关闭可选低阈值剔除：`--below-gib <GiB>` 或 `--off` 二选一（只改 `threshold_bytes` 一个字段，其他字段不动，保存前自动备份） |
| `selftest` | 离线自测（1734 项，不联网、不改云盘） |

**阈值说明（2026-12-26 拆分）**

- **固定广告小视频剔除**：恒定 50 MiB（`AD_VIDEO_MAX_BYTES = 52428800` 字节），不可配置、不可关闭。待整理目录里任何视频（含假番号/失败前缀/本应 hold）严格小于 50 MiB 时最优先 `action=trash`、`reason=below_ad_threshold`；非视频不受影响。计划/执行报告与任务总结独立列出「广告小视频剔除（固定 50 MiB）」。
- **可选低阈值剔除**：`threshold_bytes` 默认 `0`（关闭）；可用 `config-threshold --below-gib <GiB>` 持久开启（或 `--off` 关闭），或 `plan`/`organize`/`apply` 单次 `--below-gib FLOAT` 覆盖（`0` 关闭，不写配置）。启用后体积严格小于阈值的视频 `reason=below_threshold`；同时命中固定广告只记广告，不重复统计。`audit` 保持原语义，用 `threshold_bytes` 统计 `LTX` 下低于阈值的目录。
- 旧计划（`plan_version<=15`）被拒，当前 `plan_version=16`。

- 环境差异：Linux / fnOS 用 `bash scripts/mdx.sh <子命令>`，Windows 用 `python mdx_tool.py <子命令>`。
- 改三个目录只能走 `config-set-dirs`（或 `config-init --force`），且必须原样输入确认文案 `确认修改目录`；`--force` 只表示允许覆盖已有配置，不能代替二次确认。

## 必须知道的规则与安全边界

- 只使用三个配置根目录（`source_root` / `dest_root` / `failed_root`）作为路径白名单。
- 三个目录必须由使用者明确给出，助手不得列盘扫描或凭现有目录名推断候选。
- 云盘删除一律移入回收站，不永久删除、不清空回收站。
- 限速 0.7 秒/请求、并发不超过 4，不可调高。
- 所有写操作写后回读复核，并记入运行目录。
- 识别失败只加原因前缀保留或迁入 `failed_root`，不删除、不覆盖。
- 令牌加密保存不写明文；日志、报告、错误信息不输出令牌。
- 隐私模式只影响终端/报告输出，本地运行目录明细仍完整保留。
- 历史库、报告与规格缓存都在本机，不写入云盘。
- TgtoDrive 同步钩子默认关闭，只做一件事：触发用户指定同步组的立即同步；**CLI 不创建/修改同步组**，需先在 TgtoDrive「手动 STRM 同步」手动建好组，再用 `tgto-groups` 查到组 ID 并填入 `tgto_group_id`（字段与触发规则见参考文档）。该钩子为过渡功能，已冻结，不再新增功能，后续由 TgtoDrive 通用「STRM 变更守卫」插件替代。
- 运行目录下的 `apply.lock` / `repair.lock` 为进程锁临时文件：`release()` 时自动删除（正常结束、异常或中断均会清理）；Windows 上若删除瞬间恰有其它进程打开同名锁文件，可能残留 0 字节文件，可忽略或手动删除，不代表占用中（真正占用时进程会报未获取到进程锁）。
- CLI 只提供整理与「触发指定同步组立即同步」等子命令；不要把 OpenList / TgtoDrive 的 API 令牌交给能直接调 API 的 agent（两者都是全权限凭据，绕过 CLI 就无法约束）。

## 环境与数据位置

- Python 由设备提供（3.10+），运行时不需要安装第三方包；`ffprobe` 优先用系统 PATH，缺失时回退内置。
- 配置、历史库、规格缓存、本地密钥默认在 `~/.config/mdx-tool/`；运行目录默认在工具目录下的 `runs/`（可用 `runs_dir` 改到别处）。
- 重装、升级或替换技能包不会带走 `~/.config/mdx-tool/` 里的配置与历史库；如需保留运行报告，重装前先把 `runs_dir` 指向技能目录之外。

## 延伸文档

- [`docs/整理流程规范.md`](docs/整理流程规范.md)：首次配置、目录锁定、日常一条龙、失败前缀、报告与历史库规则。
- [`docs/任务总结报告规范.md`](docs/任务总结报告规范.md)：每次命令结束自动输出的【任务总结报告】机制、终端块与 `summary.json`/`summary.md` 格式、落盘位置、退出码映射、隐私模式与 `selftest` 例外，以及 agent 汇报硬规则与模板。
- [`docs/文件夹版本规则说明.md`](docs/文件夹版本规则说明.md)：把待整理目录里指定文件夹及其子目录内的文件统一强制为某版本（`folder-rule` 命令）、整理后被指定的文件夹本身保留不删除（子目录文件仍强制版本、空子目录按普通空目录清理），以及路径隔离与重名情况的用法与注意事项。
- [`docs/维护与安全参考.md`](docs/维护与安全参考.md)：完整配置字段（含 `threshold_bytes` 默认 0 与固定广告常量）、`config-threshold` / `prune-small` 等命令行为、令牌与配置安全、隐私边界、TgtoDrive 钩子、`history-rebuild` 快照、故障排查、开发与打包约定。
- [`CONTRIBUTING.md`](CONTRIBUTING.md)：开发检查与提交前隐私检查。
- [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)：第三方来源、许可与分发注意事项；内置 ffprobe 构建见 `tools/ffprobe/BUILD.md`。

## 许可

本项目以 GNU General Public License v3.0 发布，详见 `LICENSE`。无码番号判定逻辑参考自 MDCx（GPL-3.0），FFmpeg/ffprobe 等第三方组件的来源、许可与分发注意事项详见 `THIRD_PARTY_NOTICES.md`。
