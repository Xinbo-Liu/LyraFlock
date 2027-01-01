# 贡献指南

建议从一个容易验证的小改动开始。在提交说明里写清楚谁遇到了什么问题、你改了什么，以及其他人怎样验证效果。

## 准备改动

1. 如果问题可能涉及越权访问、凭据或用户资料，请先阅读[安全反馈](SECURITY.md)，暂时不要公开讨论或提交相关内容。
2. 在完整克隆的仓库中，基于目标仓库默认分支的最新提交新建一个短期分支。例如，修改入门指南可以用 `git switch -c docs/first-message`。新增功能用 `feat/*`，修复问题用 `fix/*`，更新文档用 `docs/*`，重构用 `refactor/*`。
3. 更新文档时，先找到维护这段内容的源文件，按[文档维护约定](docs/governance/writing_conventions.md#按改动选择检查)运行相应检查。第一次改界面，可以从[改一处附件菜单](docs/development/first_change.md)开始。准备修改字段或任务行为时，请先查阅[修改与排障路径](docs/development/changes.md)。

涉及智能体时，请说明影响的是个人、组织还是平台范围。修改[目录与发布](docs/module_design/agent_management.md)要同时核对草稿、已发布版本和运行中的任务。修改[协作调度](docs/module_design/collaboration.md)要说明受影响的步骤、下游结果以及保留的工作。

## 验证与提交

在仓库根运行 `git diff --check`，用 `git status --short` 复查新增文件。以文档改动为例，在已安装项目开发依赖、可导入 `src/` 的环境中检查链接。新增文件或改变职责时也检查导航。

```sh
python -B -m scripts.docs.check_document_links
python -B -m scripts.docs.sync_repository_responsibilities --check
```

导航有差异时先核对来源，用职责同步器的 `--write` 更新，再用 `--check` 复核。不要手改生成区或冻结合同。代码改动应补充能复现原问题的用例，按[测试范围](tests/README.md)检查正常与失败路径。

提交前检查暂存差异，去掉凭据、用户数据、运行目录和构建产物。向 `main` 提交 PR，写明改动理由、复现步骤、实际运行的检查及结果、未验证项。界面改动可附使用合成数据的脱敏截图。合并后清理短期分支。

产品标签由[应用版本](release/current.json)加前缀 `v` 得出，例如 `v1.0.0`。推送到 `main` 不会发布版本。容器镜像和安装附件按[单机容器发行流程](release/README.md#工作台单机容器发行)从受保护标签单独发布。发布范围见[更新日志](CHANGELOG.md)。贡献前请确认有权提交相关代码与素材，并保留适用的[许可说明](THIRD_PARTY_NOTICES.md)。
