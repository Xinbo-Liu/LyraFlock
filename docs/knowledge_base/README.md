# 知识库文档

需要让智能体反复查阅同一批资料时，可以把资料放进知识库。[知识库如何补充对话](../../src/business_workbench/interaction.md#6-资料怎样补充聊天)介绍如何在对话中选用资料、从引用回到原文。文件刚上传却搜不到时，先检查[这个版本是否已发布并启用](../../src/business_workbench/interaction.md#5-构建评测与启用)，再确认自己仍有读取权限。

只想让智能体临时读一份文件？把它作为[本条消息的附件](../getting_started.md#提问并查看原文)发送即可。初次使用对话或创建智能体，请参阅[工作台入门](../getting_started.md)。

<a id="权威入口"></a>

## 如何查找技术规范和安装说明

- [知识库技术规范](contract/README.md)列出各篇文档和程序必须遵守的规则。[完整性清单](contract/SHA256SUMS.txt)保存各文件的校验值，用来判断文件是否发生变化。
- [安装指南](../../deploy/workbench_host/README.md)介绍如何准备主机、使用权限受限的辅助程序和维护服务。涉及页面操作与账号管理时，请查阅[工作台](../../src/business_workbench/README.md)。
- 语义版本取 `release/current.json#/module_versions/knowledge_base_contract`，应与 `contract/candidate-lock.json#/document_version` 相等。当前入口固定为 `contract/`，历史版本由 Git 保存。

请将测试日志、临时部署数据和操作记录放在本目录之外。判断当前环境能否使用某项功能时，请同时查看代码实现、部署配置和实际运行结果。

- 了解资料如何流转，请看[架构与选型](contract/architecture_and_selection.md)。查找某条规则的定义，请从[专题索引](contract/specifications/README.md)选择对应的文档。
- 文件上传后还搜不到，先看[导入与构建](contract/specifications/import_and_build.md)，再按[控制面规范](contract/specifications/control_plane.md)查询发布进度。
- 想知道谁能读取资料、引用依据来自哪里，请分别查阅[资料治理](contract/specifications/governance.md)和[查询与回答](contract/specifications/query_and_answers.md)。
- 准备上线时，请对照[部署与交付](contract/specifications/delivery_and_operations.md)和[评测要求](contract/specifications/evaluation.md)检查实际环境。需要恢复数据时，请先确认[备份与恢复条件](contract/specifications/recovery.md)。

<a id="当前合同校验"></a>

## 怎样检查规范文件是否完整

`scripts.docs.knowledge_base.check_contracts` 会检查 Markdown 格式、各项规则由哪份文档维护、候选锁文件的结构和构建产物，
也会检查策略、数据之间的关系以及文件引用。检查只依据当前候选锁文件，不依赖上一版候选文件或版本差异白名单。

检查工具只读取发布版本信息、已冻结的规范目录和摘要清单，并在检查过程中反复确认所读文件和目录没有被替换。
它不会查找旧版目录或扫描全部提交记录。需要追溯历史时，请查阅 Git。

下面的命令分别用于检查和写入文件摘要。

```text
python -B -m scripts.docs.knowledge_base.sync_checksums --check
python -B -m scripts.docs.knowledge_base.sync_checksums --write
```

生产语料、索引、数据库内容、嵌入、模型权重、Secret、备份和私有评测集均位于仓库外。

安装身份、宿主 helper 与镜像来源、构建清单和镜像核验，统一见
[交付规范：安装身份与资源隔离](contract/specifications/delivery_and_operations.md#installation-identity)。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[contract/](contract/README.md)** — 知识库合同入口（冻结，只读）

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
