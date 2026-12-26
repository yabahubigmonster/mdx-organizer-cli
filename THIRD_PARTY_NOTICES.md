# 第三方声明与致谢

本项目以 GNU General Public License v3.0（见根目录 `LICENSE`）发布。以下列出项目使用或参考的第三方成果；相关声明随项目保留，不改变第三方原始许可证。

## MDCx

- 项目：MDCx（Movie metadata scraper）
- 仓库：<https://github.com/sqzw-x/mdcx>
- 上游许可证：GNU General Public License v3.0
- 上游声明说明：上游仓库页面标注 GPL-3.0，并附有其项目使用条款；使用或再分发时请同时遵守上游声明与适用法律。
- 本项目使用部分：`mdx_ops/third_party/mdcx.py` 中的无码番号前缀表与正则判断逻辑，提取并改写自上游 `mdcx/number.py::is_uncensored`。
- 国产识别规则参考：`mdx_ops/naming.py` 中的离线国产识别规则（路径关键词、番号前缀、有边界 token）与 `mdx_ops/nfo_hints.py` 中的 NFO 判定纯函数，规则参考自上游 `mdcx/core/file.py`、`mdcx/core/file_crawler.py`、`mdcx/core/nfo.py`、`mdcx/models/types.py`、`mdcx/config/v1.py` 的相关判定思路，由本项目独立重写为离线、可配置的规则与接口；当前版本不启用 NFO 读取，不复制上游代码。
- 本地修改：抽取为独立模块、重命名符号与补充注释；无码判定规则等价，国产规则按本工具目录与离线场景调整。
- 上游版权归 MDCx 原作者所有；本项目仅保留来源声明，不主张对上述第三方片段的所有权。

## FFmpeg / ffprobe

- 项目：FFmpeg（<https://ffmpeg.org/>）
- 本项目可选用内置极简静态 `ffprobe`：基于 FFmpeg 8.1.2 构建的 Windows x64 `tools/ffprobe/ffprobe.exe` 与 Linux x86_64 `tools/ffprobe/ffprobe`（仅启用封装解析、字幕流元数据与本地 HTTP Range 相关能力，禁用编解码器与滤镜；构建配置未启用 `--enable-gpl`）。
- 当前极简构建未启用 `--enable-gpl`，按 LGPL 2.1+ 发布。发布包随附上游许可证全文 `LICENSES/FFmpeg-LGPL-2.1.txt`；对应源码为 FFmpeg 8.1.2（<https://ffmpeg.org/releases/ffmpeg-8.1.2.tar.xz>），完整构建参数与对上游 `configure` 的一处链接参数调整见 `tools/ffprobe/BUILD.md`，可按该说明重新构建并替换内置 `ffprobe`。本项目的 `tools/` 目录不包含 FFmpeg 源码。
- `ffprobe_path` 配置为 `"auto"` 时优先使用系统 PATH 中通过校验的 `ffprobe`，系统候选缺失或校验失败时再回退到项目内置二进制；显式配置的 `ffprobe_path` 优先级最高且不会静默回退。

## 其他

- 本项目仅通过 OpenList HTTP API 访问云盘，不包含 OpenList 源码；OpenList 的使用遵循其各自许可证与部署条款。
