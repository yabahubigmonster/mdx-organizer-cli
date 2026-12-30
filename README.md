# MDx整理工具

版本：**1.11.0-beta.1**（预览版）

本地 Python 命令行整理工具，同时以 Agent 技能包（`mdx-organizer`）分发：主力与默认流程是 `backend="openlist"` 网盘整理（通过 OpenList HTTP API 整理网盘视频番号、去重并归档）；另附带默认关闭的本地直连附属功能（须显式 `backend="local"`，使用 `LocalClient` 整理本机目录，删除走系统回收站，不连接 OpenList、不使用云盘令牌）。每条命令执行一遍就退出——不常驻后台、不需要另装数据库服务，只用设备自带的 Python 3.10+ 标准库和随包内置的 `ffprobe`。

文档导航：日常用法看本页；完整规则见 [`docs/整理流程规范.md`](docs/整理流程规范.md)；「文件夹 → 版本」规则与整理后保留文件夹的用法见 [`docs/文件夹版本规则说明.md`](docs/文件夹版本规则说明.md)；每次命令结束自动输出的「任务总结报告」与 agent 汇报硬规则见 [`docs/任务总结报告规范.md`](docs/任务总结报告规范.md)；配置字段、令牌安全、扫描快照与开发维护细节见 [`docs/维护与安全参考.md`](docs/维护与安全参考.md)。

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
- 任务总结：任务类命令（`organize`/`plan`/`apply`/`repair`/`doctor`/`audit`/`prune-small`/`purge`/`history-import`/`history-rebuild`）结束都会在 stdout 末尾输出固定格式的【任务总结报告】块（`--json` 模式不打印块），并写同目录的 `summary.json` / `summary.md`（无自带运行目录的命令写到 `<runs_dir>/_summaries/`，仅保留最近 100 个文件）；轻量命令（`status`/`history`/`find`/`parse`/`privacy`/`folder-rule`/`config-*` 等）成功时不输出块也不写摘要，失败时照常输出，详见 [`docs/任务总结报告规范.md`](docs/任务总结报告规范.md)；
- 历史库：`python mdx_tool.py history` 查看已归档记录。

## 它怎么工作

扫描待整理目录 → 识别番号、版本与分类 → 按标准命名改名、移动、去重择优（较差或重复项移入回收目录/回收站）→ 用 `ffprobe` 探测分辨率与内封中文字幕 → 写后回读复核 → 写本地历史库并出最终报告。完整规则见流程规范。

## 本地直连模式（`backend=local`，默认关闭的附属功能）

**本地模式是默认关闭的附属功能，主力/默认流程始终是网盘整理（OpenList/云盘）；日常使用无需配置本地模式。** 默认 `backend` 为 `"openlist"`，不做自动探测切换、不弹窗提示启用；只有在配置中显式写 `"backend": "local"`（或 `config-init --backend local`）时才启用。云盘（openlist）模式的 doctor、删除、默认路径与行为完全不变。

本地模式直接读写本机文件系统（不经 OpenList / OpenList Local 驱动），与网盘模式严格隔离。

```powershell
# 交互式：只询问本机三个根目录、历史库/规格缓存/ffprobe 路径，不问 OpenList 地址与令牌
python mdx_tool.py config-init --backend local

# 非交互式：本机原生绝对路径（示例为 Windows；POSIX 形如 /mnt/media/待整理）
python mdx_tool.py config-init --backend local --output D:\mdx_local_config.json `
  --source-root "D:\Media\待整理" --dest-root "D:\Media\已整理" --failed-root "D:\Media\识别失败"
python mdx_tool.py doctor --config D:\mdx_local_config.json
```

配置示例（手写配置文件也可）：

```json
{
  "backend": "local",
  "source_root": "D:/Media/待整理",
  "dest_root": "D:/Media/已整理",
  "failed_root": "D:/Media/识别失败",
  "probe_specs": true
}
```

- **路径与隔离规则**：`source_root`/`dest_root` 必填，`failed_root` 可空；三者必须是本机原生绝对路径、解析符号链接后互不嵌套且不相同，拒绝文件系统根（`/`、`C:\`）、`..` 段、空/`.` 和 UNC/网络路径（`\\server\share`，v1 不支持）。内部统一为规范 posix 形式（Windows 如 `C:/...`，盘符大写；比较大小写不敏感）。
- **本地默认路径（未显式指定时）**：`history_db` 为 `~/.config/mdx-tool/mdx_history_local.sqlite3`，`spec_cache` 为 `~/.config/mdx-tool/spec_cache_local.json`，`runs_dir` 默认工具安装目录下 `runs-local/`（任务总结摘要回落目录一致）。`local_trash_dir` 与自建回收目录已移除；旧配置残留 `local_trash_dir` 按未知字段忽略（保存配置时清理），不启用任何自建回收目录。
- **双向隔离**：`LocalClient` 每次文件系统操作都强制路径位于三个根白名单内（含经父目录符号链接逃逸检查）并受 `excluded_paths`/`exclude_names` 约束。本地模式永不创建 `OpenListClient`、不联网、不解密也不读取 `OPENLIST_TOKEN` 或 `base_url`；`OPENLIST_*` 路径/URL 环境变量覆盖不生效。历史库建 `mdx_meta` 表记录 `backend`（不升 schema 3；无 meta 的旧库视为 `openlist`）：本地库给网盘配置用、或云盘库给本地配置用都会抛清晰 `ConfigError` 拒绝，且在任何迁移/清空/写入之前拦截。计划（`plan_version=19`）与 `repair` 计划均绑定 `backend`，云盘计划不能被本地配置 `apply`，反之亦然。本地模式不触发 TgtoDrive 同步钩子，`tgto-groups` 在本地模式直接拒绝。
- **文件移动与整理规则**：`move`/`rename` 目标已存在时报错绝不覆盖（对齐 `overwrite=False`）；同盘优先 `os.rename`，跨设备（EXDEV）时检查剩余空间 → 复制到目标目录 `.mdx_tmp_*` 临时名并 fsync/校验大小 → 原子无覆盖落位 → 删除源文件，中途失败清理临时文件并保留源。
- **删除一律走系统回收站（`mdx_ops/system_trash.py`）**：整理淘汰/附属文件回收、`prune-small`、`purge` 都调用系统回收站，**绝不静默永久删除源文件**；只有确实为空的目录才直接 `os.rmdir`（无内容可丢），非空目录整目录进回收站。任何回收站不可用、容量不足、权限不足或操作失败都会抛错保留源文件（`purge`/`prune-small`/整理复核仅在确认条目消失后才同步删除历史库对应记录，失败项不删历史）。工具不自动清空系统回收站、不管理回收站内部内容；用户在系统里手动清空回收站等于永久删除，需自行注意。
  - **Windows 回收站边界与预检**：Windows 每卷回收站有容量上限（默认约为卷容量的 5%，注册表 `MaxCapacity`（MB）或组策略 `RecycleBinSize`（百分比）可改）；U 盘/可移动盘（`DRIVE_REMOVABLE`）、网络映射/UNC（`DRIVE_REMOTE`）、光驱、卷回收站被关闭（`NukeOnDelete=1`）或被组策略禁用（`NoRecycleFiles=1`、`RecycleBinSize=0`）时，删除不会进回收站。工具在删除任何项前逐项做预检：目录先递归统计总大小与文件数（不跟随符号链接目录/reparse point），检查 `GetDriveTypeW == DRIVE_FIXED`、卷 GUID 对应注册表 `NukeOnDelete`/`MaxCapacity`、`HKCU`/`HKLM` 组策略与 `SHQueryRecycleBinW` 当前占用；`used + item_size + 4096*file_count >= cap`（含边界相等）即拒绝并报中文原因保留文件（提示可清空回收站或调大容量后重试）。通过后用 `SHFileOperationW`（`FO_DELETE`，`pFrom` 为完整绝对路径双 NUL 结尾，flags = `FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_SILENT`，不含 `FOF_WANTNUKEWARNING`），校验返回码 0、未中止、源路径已消失；事后复核 `SHQueryRecycleBinW` 统计增长，若源消失而统计未增长则显式上报「未能确认进入回收站，可能已被永久删除」（此极端情况无法自动回滚，仅在结果/汇总告警）。另外，Windows 资源管理器原生行为在文件过大/回收站满时会提示后永久删除，而本工具预检后不放行此类删除，工具层面绝不主动走永久删除回退。
  - **Linux 回收站（遵循 [freedesktop.org Trash 规范](https://specifications.freedesktop.org/trash/latest/) 1.0，纯标准库，不依赖 `gio`/`trash-cli`）**：Home trash 为 `$XDG_DATA_HOME/Trash`（未设或空则 `~/.local/share/Trash`），含 `files/` 与 `info/`。与 home trash 同文件系统直接写入 home trash；跨文件系统从目标所在挂载根 topdir（按 `st_dev` 向上定位，符号链接本体按 `lstat` 判断）优先用 `$topdir/.Trash/<uid>`（要求 `.Trash` 存在、是目录、非符号链接、带 sticky bit 且可写），否则 `$topdir/.Trash-<uid>`，两者均不可用则回退 home trash（跨设备复制，failsafe）。先在 `info/` 用 `O_CREAT|O_EXCL` 原子创建 `<name>.trashinfo` 占名（重名依次 `<stem>.1`、`<stem>.2`…，`files/` 绝不覆盖），写 `[Trash Info]`、`Path=`（UTF-8 字节 percent-encoded，保留 `/`；home trash 写绝对路径、topdir 回收站写相对 topdir 路径且不带前导 `/` 不含 `..`）与 `DeletionDate=YYYY-MM-DDThh:mm:ss`（本地时间），info 与 files 一一对应，桌面文件管理器可直接看见/恢复。同设备 `os.rename` 整体移动；跨设备先复制到 `files/` 临时名（保留扩展名，目录 `copytree` 逐文件 `copy2`）并校验大小、改名落位后才删源，失败清理临时文件/回收站副本/临时 info 并保留源；删源失败报错并回滚副本、保留源。
  - **Linux 容量与桌面环境说明**：freedesktop 规范本身没有回收站容量上限，不会仅因「文件过大」被本工具直接永久删除；但部分桌面环境（GNOME/KDE 等）可能按自身策略自动清理回收站，工具不控制也不干预。无桌面环境时回收站目录仍在 `~/.local/share/Trash`，可用文件管理器、`gio trash` 或 `trash-cli` 查看/恢复。
- **符号链接与探测**：目录符号链接 `is_dir=False`，不递归进入；文件符号链接按链接本体扫描与移动（不解析目标内容）。`ffprobe` 直接传入本机文件路径，不建 `LocalRangeProxy`、不受 100 MiB / 16 次 Range 预算约束，超时与失败 `unknown` 缓存结构不变。`request_interval`（0.7 秒限速）与 `dir_settle_seconds` 在本地模式强制为 `0.0` 不生效；任务总结里 `api_calls` 为 0 属正常。固定 50 MiB 广告剔除、可选低阈值、`folder_version_rules`、号归一与历史库规则与网盘模式完全一致。
- **`doctor` 读写权限实测与系统回收站检查（三个根探测非纯只读）**：本地模式 `doctor` 完全不连 OpenList，JSON 带 `"backend":"local"`；对 `source_root`/`dest_root`/`failed_root`（若配置）逐项做 `os.scandir` 真实遍历读测试与写测试：以 `O_CREAT|O_EXCL` 独占创建 `.mdx_doctor_probe_<pid>_<rand>.tmp` 临时文件，写入少量字节并 flush/fsync、关闭、读回比对，最后在 `finally` 中删除（绝不覆盖已有文件，失败也不留残文件；根读/写失败均为 critical 失败，退出码 1）。另含非破坏的 `system_trash` 检查（不删文件、不写探测文件、不弹 UI）：Windows 检查各根所在卷是否本地固定磁盘及回收站是否被关闭/禁用（不可用则 critical 失败，因本地删除会失败）；Linux 检查 home trash 或父目录可创建/可写性（不可写/权限不足时给出明确提示，非 critical 警告）。`runs_dir`、ffprobe、历史库、规格缓存、阈值与隐私检查保留；`--privacy` 下不泄露真实路径与用户名。云盘模式 `doctor` 行为保持原样（仅 JSON 含 `"backend":"openlist"`）。
- **已知限制（v1）**：不支持 UNC/网络路径；单 `source_root`；工具不提供永久删除（`--permanent` 不存在，删除走系统回收站且失败即拒绝保留源；但 Windows 原生「资源管理器删除」或用户手动清空回收站不受工具控制）；不跟随目录符号链接；跨盘移动为“复制+校验后删源”（比同盘改名慢且需要目标盘额外空间）。

## 常用命令速查

| 命令 | 用途 |
| --- | --- |
| `config-init` | 首次配置向导（`--backend {openlist,local}` 默认 openlist 网盘主力模式；openlist 令牌交互输入不回显；local 为默认关闭的附属功能，不生成/保存令牌，可用 `--runs-dir` 指定运行目录） |
| `doctor` | 体检：openlist 模式浅层只读检查配置/OpenList/ffprobe/根目录（零变化）；local 模式实测三个根读写权限（临时探测文件自动删除）并非破坏检查系统回收站可用性 |
| `organize` | 日常一条龙整理（默认入口）；可选 `--below-gib FLOAT` 本次覆盖可选低阈值（不写配置） |
| `plan` | 只读预览，生成 `runs/<时间戳>/plan.json` 等计划文件；可选 `--below-gib FLOAT` 本次覆盖可选低阈值（不写配置） |
| `apply` | 按计划执行写操作，需加 `--yes`，可断点续跑；若计划用了单次 `--below-gib`，须传相同 `--below-gib` 通过绑定校验 |
| `repair` | 已整理目录按当前命名规则原地归一（默认预览，`--yes --run-dir <目录>` 才执行） |
| `prune-small` | 用途 1：单次清理已整理目录 `dest_root` 内低于 `--below-gib` 的视频及其外挂字幕/空目录（破坏性；警告含「删除有风险，别拿一时圣贤当永久！！！」；默认只预览、零写入；`--yes --confirm-prune 确认清理已整理目录` 才执行；单次操作、不持久化阈值；执行前备份历史库并同步删除对应记录） |
| `find` | 按番号只读定位历史库与 `dest_root` 中的已整理目录/散文件（兼容 `LUXU-0254` / `259LUXU-0254` / `LUXU-254` 等写法）；可选 `--scan` 强制扫描兜底；零云盘写请求；B 类命令成功静默，`--privacy` 隐藏所有路径/文件名/目录名 |
| `purge` | 按 `--number <番号>`（删匹配番号目录全部内容与分类根同名散文件并回收空目录）或 `--path <相对 dest_root 路径>`（删单文件或递归删目录）定向删除 `dest_root` 内目标（破坏性；默认只预览；`--yes --confirm-purge 确认删除已整理文件` 才执行；受保护层不可删；openlist 调 `fs/remove`（是否进云盘回收站取决于云盘设置），local 移入系统回收站（预检/容量/权限失败即拒绝保留文件）；删前备份历史库、删后回读并事务同步删历史行；写 `runs/<时间戳>_purge/purge.json`） |
| `status` | 查看某次运行目录的执行进度 |
| `history` | 只读查看本地历史库；`--number <番号>` 按归一番号匹配（如 `LUXU-254` 可命中库内 `259LUXU-0254`） |
| `audit [--deep] [--dup-size]` | 只读巡检已整理目录；`--dup-size` 额外检查历史库中「大小严格大于 50 MiB 且字节数相同、但归一番号不同」的记录组（结果 JSON 带 `dup_size` 字段，任务总结带「同字节跨番号组数」；`--privacy` 隐藏路径与文件名；历史库未启用/不存在时 `enabled=false`，不算错误、退出 0） |
| `history-rebuild` | 手动限速只读扫描 `dest_root` 重建历史库（默认只预览）；结果 JSON 附 `duplicate_size_groups` / `duplicate_size_group_count` 同字节跨番号统计（不含路径/文件名）与文本提示，不阻断重建 |
| `history-rebuild --yes --from-rows <快照>` | 用已保存的扫描快照直接写库，不重扫、不访问云盘 |
| `parse` | 离线解析文件名，查看分类与目标名 |
| `privacy` | 开启/关闭持久隐私模式（只影响输出） |
| `folder-rule` | 管理"文件夹 → 版本"规则（`list` / `add` / `remove`；版本强制覆盖指定文件夹及其全部子目录内的文件，整理后仅指定的文件夹本身保留不删除、其空子文件夹按普通空目录清理；规则按相对路径隔离、不误伤同名嵌套目录，详见使用说明） |
| `config-threshold` | 持久设置/关闭可选低阈值剔除：`--below-gib <GiB>` 或 `--off` 二选一（只改 `threshold_bytes` 一个字段，其他字段不动，保存前自动备份） |
| `selftest` | 离线自测（2183 项，不联网、不改云盘与本地业务数据） |

**阈值说明（2026-12-26 拆分）**

- **固定广告小视频剔除**：恒定 50 MiB（`AD_VIDEO_MAX_BYTES = 52428800` 字节），不可配置、不可关闭。待整理目录里任何视频（含假番号/失败前缀/本应 hold）严格小于 50 MiB 时最优先 `action=trash`、`reason=below_ad_threshold`；非视频不受影响。计划/执行报告与任务总结独立列出「广告小视频剔除（固定 50 MiB）」。
- **可选低阈值剔除**：`threshold_bytes` 默认 `0`（关闭）；可用 `config-threshold --below-gib <GiB>` 持久开启（或 `--off` 关闭），或 `plan`/`organize`/`apply` 单次 `--below-gib FLOAT` 覆盖（`0` 关闭，不写配置）。启用后体积严格小于阈值的视频 `reason=below_threshold`；同时命中固定广告只记广告，不重复统计。`audit` 保持原语义，用 `threshold_bytes` 统计 `LTX` 下低于阈值的目录。
- 旧计划（`plan_version<=18`）被拒，当前 `plan_version=19`（17 起因判重身份键语义变更作废，18 起新增 `backend` 执行绑定，19 起规格探测失败原因细分与前缀协议扩展；旧计划需重新 `plan`）。

**番号身份归一、历史库 schema 3 与同字节跨番号复核（2026-12-30）**

- **番号归一身份**：`naming.number_key(number)` 统一输出内部键「系列 + 数字值」——去空白转大写，按最后一个 `-` 或 `_` 拆左右两段，右段全为数字且左段去掉开头数字前缀后以字母开头时，返回 `<系列>-<数字整数值>`（如 `259LUXU-0254` / `259LUXU-254` / `LUXU-254` → `LUXU-254`，`ABP-0146` / `abp146` → `ABP-146`；左段全数字如 `120115_318` 或非标准格式回退大写原串，纯数字/空串原样返回）。判重键 `content_key` 改为 `number_key(number)|extra|part`（number 为空时返回 `""`），因此不同前缀/前导零写法不再各算一个身份；`extra`（FLAB 片段）与 `part`（分集）仍独立区分，不会误并不同分集。`number_match_keys` / `numbers_match` 也基于 `number_key` 生成匹配键（不再使用 `LUXU:254` 冒号结构键），planner、执行写库、`history-rebuild`、`history --number` 与 `find`/`purge` 全仓共用这一套归一。**展示与落盘保持原串**：`number` 展示字段、目录名与文件名都不改成归一键。
- **历史库 schema 3 迁移**：`SCHEMA_VERSION = 3`。旧版本库在可写打开（或只读入口 `open_existing` 首次打开）时自动迁移：先把原库备份为 `<db>.bak_schema{旧版本}_{时间戳}.sqlite3`，再在单事务内按新 `identity_key` 分组、按 `compare_rank` 留优并保留组内最早 `first_organized_at` 重建表。凡被合并掉的旧行会写入同目录 `<db>.migration_conflicts_<时间戳>.json`（仅存在冲突时生成，纯本地文件、不含令牌），并在 `HistoryDB` 实例暴露 `migration_conflicts_file` 与 `migration_conflicts`（列表），绝不静默丢行；迁移幂等、事务内完成，不删除任何云盘文件。
- **同字节跨番号 hold 人工复核**：`_evaluate_against_existing` 中历史库主记录未命中（含陈旧记录忽略后）时，若候选视频大小**严格大于 50 MiB**（`AD_VIDEO_MAX_BYTES`），查 `history_db.find_by_size(size)`；若存在 `number_key(记录.number) != number_key(候选.number)` 的行（排除无番号行、hold 行与同归一番号的不同分集/片段），则置 `action="hold"`、`reason="possible_duplicate_same_size"`，并在 `possible_duplicates` 附上 `number / target_path / size_bytes` 列表后直接返回——**不归档、不删除、不走替换**，需人工核对确认后再处置（可配合 `audit --dup-size` 查存量、`find` 定位后按需处理）。大小 ≤ 50 MiB 不触发。同批或跨批次候选的分集分组 `split_candidates` 也改按 `number_key` 归组（组展示 `number` 取首条原串）。

**已整理目录定向管理（find / purge）**

- 定位：`python mdx_tool.py find --number LUXU-254`（只读查历史库并核验云端；无命中自动扫描 `dest_root` 兜底，也可加 `--scan` 强制扫描；加 `--json` 纯 JSON 输出）。需要 agent 或用户单独处理某个已整理文件时，先用 `find` 定位，不要绕过 CLI 直接调 OpenList API。
- 预览删除：`python mdx_tool.py purge --number LUXU-254`（默认删整个番号目录含字幕/nfo/图片等附属文件并回收空番号目录，另删分类根下匹配该番号的散文件）或 `python mdx_tool.py purge --path "LTX/某番号目录/文件.mp4"`（删单文件）/ `--path "LTX/某番号目录"`（递归删目录；路径必须在 `dest_root` 内，拒绝 `..`/绝对路径/`.`，分类根与 `其他/<番号族>` 受保护）。
- 执行删除：在预览命令后加 `--yes --confirm-purge "确认删除已整理文件"`（两者缺一不可；不加 `--yes` 即使给了短语也只预览）。命令只调用 OpenList `fs/remove`，不执行永久删除；是否进入云盘回收站取决于云盘/OpenList 设置，执行前请自行确认可恢复性。本命令为单次定向删除，不写入/不保留任何规则设置；执行时先备份历史库（`*.bak_purge_*.sqlite3`），删除后回读确认，再事务同步删除已删除/已不存在文件的历史记录并写 `runs/<时间戳>_purge/purge.json` 与任务总结。不支持 `--mode` / `--like` / `--sync` 等扩展开关，也不触发 TgtoDrive 钩子。

- 环境差异：Linux / fnOS 用 `bash scripts/mdx.sh <子命令>`，Windows 用 `python mdx_tool.py <子命令>`。
- 改三个目录只能走 `config-set-dirs`（或 `config-init --force`），且必须原样输入确认文案 `确认修改目录`；`--force` 只表示允许覆盖已有配置，不能代替二次确认。

## 必须知道的规则与安全边界

- 只使用三个配置根目录（`source_root` / `dest_root` / `failed_root`）作为路径白名单。
- 三个目录必须由使用者明确给出，助手不得列盘扫描或凭现有目录名推断候选。
- 云盘删除通过 OpenList 删除接口执行，工具本身不永久删除、不清空回收站（整理/prune-small 明确移入回收站；`purge` 是否进入云盘回收站取决于云盘/OpenList 设置）。
- 限速 0.7 秒/请求、并发不超过 4，不可调高（仅 openlist 模式；local 模式原生文件系统读写不应用请求限速与目录沉降，归档并发仍 ≤4）。
- 所有写操作写后回读复核，并记入运行目录。
- 识别失败只加原因前缀保留或迁入 `failed_root`，不删除、不覆盖。
- 令牌加密保存不写明文；日志、报告、错误信息不输出令牌。
- 隐私模式只影响终端/报告输出，本地运行目录明细仍完整保留。
- 历史库、报告与规格缓存都在本机，不写入云盘。
- 运行目录下的 `apply.lock` / `repair.lock` 为进程锁临时文件：`release()` 时自动删除（正常结束、异常或中断均会清理）；Windows 上若删除瞬间恰有其它进程打开同名锁文件，可能残留 0 字节文件，可忽略或手动删除，不代表占用中（真正占用时进程会报未获取到进程锁）。
- CLI 只提供整理与查询等子命令；不要把 OpenList 的 API 令牌交给能直接调 API 的 agent（全权限凭据，绕过 CLI 就无法约束）。

## 环境与数据位置

- Python 由设备提供（3.10+），运行时不需要安装第三方包；`ffprobe` 优先用系统 PATH，缺失时回退内置。
- 配置、历史库、规格缓存、本地密钥默认在 `~/.config/mdx-tool/`；运行目录默认在工具目录下的 `runs/`（local 模式未指定时默认 `runs-local/`，可用 `runs_dir` 改到别处）。
- 重装、升级或替换技能包不会带走 `~/.config/mdx-tool/` 里的配置与历史库；如需保留运行报告，重装前先把 `runs_dir` 指向技能目录之外。

## 延伸文档

- [`docs/整理流程规范.md`](docs/整理流程规范.md)：首次配置、目录锁定、日常一条龙、失败前缀、`find`/`purge` 已整理目录定向管理、报告与历史库规则。
- [`docs/任务总结报告规范.md`](docs/任务总结报告规范.md)：每次命令结束自动输出的【任务总结报告】机制、终端块与 `summary.json`/`summary.md` 格式、落盘位置、退出码映射、隐私模式与 `selftest` 例外，以及 agent 汇报硬规则与模板。
- [`docs/文件夹版本规则说明.md`](docs/文件夹版本规则说明.md)：把待整理目录里指定文件夹及其子目录内的文件统一强制为某版本（`folder-rule` 命令）、整理后被指定的文件夹本身保留不删除（子目录文件仍强制版本、空子目录按普通空目录清理），以及路径隔离与重名情况的用法与注意事项。
- [`docs/维护与安全参考.md`](docs/维护与安全参考.md)：完整配置字段（含 `threshold_bytes` 默认 0 与固定广告常量）、历史库 schema 3 迁移与冲突报告、`audit --dup-size`、`config-threshold` / `prune-small` / `find` / `purge` 等命令行为、令牌与配置安全、隐私边界、`history-rebuild` 快照、故障排查、开发与打包约定。
- [`CONTRIBUTING.md`](CONTRIBUTING.md)：开发检查与提交前隐私检查。
- [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)：第三方来源、许可与分发注意事项；内置 ffprobe 构建见 `tools/ffprobe/BUILD.md`。

## 许可

本项目以 GNU General Public License v3.0 发布，详见 `LICENSE`。无码番号判定逻辑参考自 MDCx（GPL-3.0），FFmpeg/ffprobe 等第三方组件的来源、许可与分发注意事项详见 `THIRD_PARTY_NOTICES.md`。
