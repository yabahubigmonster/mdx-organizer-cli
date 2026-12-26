# 参与开发

感谢关注本项目。项目以 GNU GPL-3.0 发布，提交贡献即表示同意以相同许可证发布。

## 开发环境

- Python 3.10 及以上（运行时仅依赖标准库）。
- 开发检查依赖见 `requirements-dev.txt`。

```powershell
python -m pip install -r requirements-dev.txt
python -m ruff check .
python -m mypy mdx_ops mdx_tool.py
python mdx_tool.py selftest
```

提交前请确保以上检查全部通过；自测套件位于 `mdx_ops/selftests/`，按模块组织，新增规则或修复缺陷时请同步补充对应用例。

## 隐私与提交注意

- 不要提交 `config.json`、`.env`、`runs/`、`*.sqlite3`、`spec_cache.json` 或其他运行产物；这些路径已在 `.gitignore` 中排除。
- 示例配置只使用占位符和本机回环地址，不要写入真实 OpenList 地址、令牌、个人目录或局域网 IP。
- 在 issue、日志或截图中分享问题前，请先移除令牌、绝对路径、文件名、番号与运行目录明细；必要时使用 `--privacy` 生成脱敏输出。
- 不要提交他人的私有数据或未获授权的第三方代码；第三方来源请记录到 `THIRD_PARTY_NOTICES.md`。

## 提交建议

- 一个提交聚焦一个主题，提交信息说明动机与影响。
- 修改整理规则、命名模型或计划结构时，同步更新 README、`mdx-organizer` Skill 文档与相关 `PLAN_VERSION` / `naming_model` 校验。
- 涉及写云盘或删除行为的改动必须保持“默认只读、显式 `--yes`、移入回收站而非永久删除”的安全约束。