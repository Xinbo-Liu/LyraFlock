# 数据库对象说明

要查表、字段或索引的用途，请从下面的数据库字典进入。每项中文说明都与定义该对象的代码放在一起，
命令行工具、自动生成的参考文档和数据库元数据共用这份说明。对象结构、权限、状态和摘要算法以实现为准。
排查具体实例时，还要单独检查数据库的实际状态，不能只看说明文件的版本。

追踪一次智能体调用时，先查[目录与版本](../database_design/agents.md)，确认使用了哪个智能体版本。再从[会话与消息](../database_design/conversations.md)中找到请求。想知道执行停在哪里，请查[任务与轮次](../database_design/tasks.md)。想知道不同步骤之间传递了什么，请查[协作与规划](../database_design/collaboration.md)。确定相关的数据表后，再到下方字典查看字段定义。

实现链接按完整源码仓库的布局定位。Linux 管理包携带本目录的字典与宿主运维入口；查看工作台开发源码
或独立知识库安装材料时，使用包描述 `source.commit` 对应的完整仓库。制品边界见[发布说明](../../release/README.md)。

## 按存储查询

从[数据库设计](../database_design/overview.md)选择领域与读写路径。下面的 PostgreSQL 字典按对象身份排序，
每张表可展开安装定义，字段条目解释含义和实现来源。主键隐含非空，未声明删除动作的外键按 PostgreSQL
默认行为处理。独立索引见建表后的语句，主键与唯一约束产生的索引随对应约束查阅。
知识库还展示分片中的访问策略。视图、函数及授权的完整定义沿条目的源码链接查看。
字典里的 SQL 是安装源摘录，没有执行上下文，不能拿来修补现有库。

- [PostgreSQL 知识目录与控制](postgres.md)　查询知识库的数据库、schema、表、字段、视图、函数、约束、索引、
  触发器和行访问策略。字典还解释了七个项目角色的职责。
- [PostgreSQL 会话与任务](conversation.md)　从会话和消息追踪到任务 JSON，查看执行租约、编号序列、查询索引和存储状态。
- [PostgreSQL 应用运维](application_operations.md)　核实数据库实例、已登记的结构、容量采样和恢复后的发布记录，查看物理数据清理的证据。
- [PostgreSQL 工作台账户](workbench_accounts.md)　查管理员账号、浏览器会话、登录尝试限制，以及执行操作时使用的身份。
- [PostgreSQL 上传暂存](workbench_uploads.md)　确认文件是否已经上传、是否生成了规范包，以及知识库导入程序是否已接手。
- [PostgreSQL 图片 OCR](workbench_ocr.md)　查看图片批次、每次识别的记录、额度消耗和资源回收状态。
- [Qdrant 检索与凭据控制](qdrant.md)　查集合模板、命名向量、payload、索引，以及控制凭据访问的标记。

```powershell
python -m scripts.operations.database_descriptions list --query 空间
python -m scripts.operations.database_descriptions show --store postgres kb_control.operation.space_ref
python -m scripts.operations.database_descriptions show --store postgres kb_control.evaluation_content.canonical_bytes
python -m scripts.operations.database_descriptions show --store conversation agent_tasks.payload_json
python -m scripts.operations.database_descriptions check
```

默认查询从当前交付资源离线读取。`show` 需要完整对象身份，函数含参数类型，约束、触发器和策略含所属关系。
对象未命中时返回退出码 1，身份留空或仅含空白时返回参数错误码 2。仅 `list` 和 `show` 支持
`--kind` 消歧与 `--query` 中英文关键词筛选。`check` 和 `sync` 处理所选存储的完整范围。
未安装可选工作台组件时，仍可查询生产存储，命令会标出不可用的工作台资源。

应用 PostgreSQL 的原生查询覆盖 schema、表、字段、视图、函数及过程、序列、约束、索引、触发器和行访问策略。
资源中单列的业务外键说明引用方向、键列、作用域和物理删除行为，跨字段检查说明共同成立的条件；这些说明优先于继承。
未单列的约束和约束索引沿用所属表的说明，不据此推断具体业务关系。由字段拥有的序列（包括 identity 或 serial 建立的序列）沿用该字段说明，
独立序列须由所属域明确提供说明。知识 PostgreSQL 中，非空约束沿用字段说明，自动索引沿用主键或唯一约束说明。
使用 `show --live` 可查询实际定义和注释，连接参数见下节。
原生对象覆盖与文字差异分别报告；覆盖完整表示每个受管对象都有说明，业务含义须结合定义与读写来源阅读。
应用各域的总述归属对应 schema；知识库的数据库总述归属其物理数据库。共享角色的字典说明不写入原生注释，
现场回执将原生对象数量与仅供字典解释的条目数量分开。

## 业务链路与数据关系

下图用粗线表示调用或读写，虚线表示视图投影，细实线表示外键。外键从引用表指向被引用表；
未另列目标字段时，两端字段同名且顺序相同。表间关系由所属 DDL 定义，跨存储交接沿应用端口追踪。

### 账号、会话与当前授权

浏览器使用工作台会话。服务端[读取账号](../../src/business_workbench/accounts.py)并由
[请求上下文](../../src/business_workbench/context.py)确定组织、角色和允许的操作。
会话和任务保存原始责任主体。后台继续执行、恢复历史任务、预览或下载文件时都要复核当前授权。
退出登录使浏览器会话失效，修改密码不会转移已有任务的归属。跨组织变更会轮换授权分区，
即使调回原组织也不能复用原分区。

工作台身份和审计见[工作台账户字典](workbench_accounts.md)。
其中 `wb_identity.account_audit.account_ref` 引用被操作的 `account.account_ref`；
`actor_ref` 记录操作者、允许为空，其定义没有账户外键，见[账户审计 DDL](../../src/business_workbench/account_audit.py)。

### 问答：从会话消息到任务轮次

[TaskService.submit](../../src/app/application/tasks/service.py) 先调用
[TaskKnowledgeAuthorization](../../src/app/application/tasks/authorization.py) 核权，再受理任务。
[PostgresTaskStore.admit](../../src/app/infrastructure/task_store/store.py) 在同一事务中写入任务、首轮及随请求提交的消息；
任务的会话引用保存在 `payload_json.metadata`，受理时核对会话归属与未删除状态。
读取任务及轮次时，`TaskService._read_authorized` 先取得来源快照，重新授权后再读取对应数据。
下图中的表均属于 `app_core`，持久字段见[会话与任务字典](conversation.md)，外键见[会话 DDL](../../src/app/infrastructure/app_core_ddl.py)。

```mermaid
flowchart TB
    service["TaskService"] ==>|核验身份与来源| authorization["TaskKnowledgeAuthorization"]
    service ==>|受理、读取| store["PostgresTaskStore"]
    store ==>|读写任务| task["agent_tasks"]
    store ==>|读写轮次| round["agent_task_rounds"]
    round -->|"FK task_ref"| task
    step["agent_task_steps"] -->|"FK (task_ref, round_number)"| round
    store ==>|提交消息| message["messages"]
    message -->|"FK (authorization_space_ref, conversation_id)"| conversation["conversations"]
```

知识工具由 [KnowledgeTaskAdapter.execute](../../src/app/application/tasks/knowledge_adapter.py) 提供本次身份快照。
[查询执行器](../../src/knowledge_base/application/query/core.py) 在混合检索时从
[Qdrant](../../src/knowledge_base/adapters/qdrant/query.py) 召回候选，再从 PostgreSQL 回读证据和治理关系；
按标识精确检索使用 PostgreSQL 目录。集合与点字段见 [Qdrant 字典](qdrant.md)，证据视图关系见下节。

### 资料导入：从上传交接到可查询证据

[UploadHandoffCoordinator.submit](../../src/business_workbench/upload_handoff.py) 准备规范包，
经[工作台管理协调器](../../src/business_workbench/control/knowledge.py) 调用
[KnowledgeControlService.accept](../../src/knowledge_base/application/control/operations.py)。
工作台核对知识库受理回执中的操作、空间和清单摘要后，更新[上传暂存记录](workbench_uploads.md)；
批次上传先入队，由后台继续交接。导入包的领取与处理见
[KnowledgeImportPackageParentRunner.run_import_package](../../src/knowledge_base/application/import_processing/operation_runner.py)，
资料版本、解析结果、规范文本和材料的落库见[导入提交函数](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

构建尝试属于一个知识版本，版本通过 `accepted_attempt_ref` 记录最终采用的尝试。
下图保留构建归属和发布证据的主要关系；`build_attempt`、`knowledge_version` 属于 `kb_control`，
其余表和视图属于 `kb_catalog`。对象语义见[知识目录与控制字典](postgres.md)。

```mermaid
flowchart TB
    attempt["build_attempt"] -->|FK 1| version["knowledge_version"]
    version -->|FK 2| attempt
    member["file_evidence_member"] -->|FK 3、4| attempt
    member -.->|发布版本、尝试| published["published_file_evidence_v1"]
    evidence["evidence_unit"] -.->|原始证据| published
    receipt["file_point_receipt"] -.->|复用点摘要| published
    published -.->|证据投影| query["query_file_evidence_v1"]
    reader["PostgresKnowledgeQueryCatalogV1"] ==>|读取| query
```

图中复合外键的列序如下，定义见[知识库外键](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。
FK 2 为 `DEFERRABLE INITIALLY DEFERRED`，默认延迟到事务提交时核验所采用尝试与版本的对应关系。

| 关系           | 引用表及字段                                                                | 被引用表及字段                                                 |
|----------------|-----------------------------------------------------------------------------|----------------------------------------------------------------|
| FK 1           | `build_attempt(space_ref, knowledge_version_ref)`                           | `knowledge_version(space_ref, knowledge_version_ref)`          |
| FK 2           | `knowledge_version(space_ref, accepted_attempt_ref, knowledge_version_ref)` | `build_attempt(space_ref, attempt_ref, knowledge_version_ref)` |
| FK 3：发布构建 | `file_evidence_member(space_ref, attempt_ref, knowledge_version_ref)`       | `build_attempt(space_ref, attempt_ref, knowledge_version_ref)` |
| FK 4：原始构建 | `file_evidence_member(space_ref, origin_attempt_ref, origin_version_ref)`   | `build_attempt(space_ref, attempt_ref, knowledge_version_ref)` |

`published_file_evidence_v1` 从成员行取得发布版本和尝试，经 `material` 的资料版本关联原始证据。
复用时，对外证据标识、父子关系及身份摘要按发布上下文计算，`origin_point_ref` 保留原证据引用；
原始构建的点摘要取自证据行，复用点摘要取自 `file_point_receipt`，未匹配回执时为空。
`query_file_evidence_v1` 再联合 `material`、`source_version` 形成证据 JSON，供
[PostgreSQL 查询适配器](../../src/knowledge_base/adapters/postgres/query.py) 读取。
这些投影与计算均见[视图定义](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

## 现场检查和同步

现场操作每次显式选择一种 `--store`。知识 PostgreSQL/Qdrant 命令在原安装宿主运行，使用原实例的
`service-installation.json`。宿主核对安装及项目镜像身份。一次性作业从该镜像读取随附的说明，
使用原控制网络、固定地址及维护身份，并挂载原 migrator Secret。Qdrant 操作另挂载原管理 API key。
CLI 不接受连接串、自由 SQL、自由集合归属或新增角色权限。
已取得完整容器 ID，但回收未确认时，命令报告 `cleanup_status=unknown` 和 `container_id`，并保留该作业的凭据副本，
供操作者在原实例核对清理结果。

```sh
python -m scripts.operations.database_descriptions check --store postgres --instance-config /path/to/service-installation.json
python -m scripts.operations.database_descriptions sync --store postgres --instance-config /path/to/service-installation.json
python -m scripts.operations.database_descriptions sync --store postgres --instance-config /path/to/service-installation.json --apply
python -m scripts.operations.database_descriptions sync --store qdrant --instance-config /path/to/service-installation.json --apply
```

用原实例安装记录替换路径占位符。默认运行 `sync` 预览当前差异，显式加 `--apply` 才写入。知识 PostgreSQL 先核对完整结构、所有者、授权和 RLS，再在迁移事务和锁预算内更新有差异的注释。未知结构拒绝写入，空库须先由原安装入口初始化。

安装结果分别给出结构状态、说明摘要和变更数。`no_op` 只描述结构。预览中的 `difference` 是当前观察值。写入回执依次给出写前差异 `before_difference`、本次写入数 `applied_count` 和事务内回读的剩余差异 `difference`。

Qdrant 只处理 PostgreSQL 空间及构建尝试登记、且实际存在的集合。活动版本指向的已采用构建尝试
决定必需的检索集合；登记链不完整或必需集合缺席时保持未核验。历史已回收的集合和无活动版本的
空空间可以没有现场集合。回执分别列出登记、必需、已核验及缺席的数量和身份。
集合结构先预检，再逐集合更新 metadata 并回读；其他 metadata 键保持原值，本项目旧说明键显式删除。中断时回执区分
已完成与待重试集合，重复执行只处理剩余差异。不存在的集合只报告，不因说明治理创建集合。
说明不进入点 payload、向量配置或内容摘要，不触发重新嵌入和索引重建。
集合中的说明摘要只绑定本类实际交付的对象，检索与凭据文案分别计算；完整资源摘要用于随包核对。
集合操作的 PostgreSQL 前置只核结构和归属登记，不读取其全文注释。前置失败仍报告目标
`store=qdrant`，集合覆盖和元数据保持 `not_verified`。

应用各职责域的说明随所属模块发布，现场核验必须显式指定 `--application-reader-profile` 的独立只读职责 Secret。
例如 `check --store conversation --live --application-reader-profile /private/core-reader.json`。
核验工作台的安装身份时可以同时传入 `--workbench-config`。
账号、上传和 OCR 仍须各自只读 profile，禁止把运行或维护凭据作为只读验证来源。检查不建库、不恢复、不改 DDL 或业务行。
`application_operations` 读取 `app_ops`，沿用同实例现有只读身份的系统目录和结构登记权限。

应用首装在结构与目录登记完成后，在同一事务内按职责域批量发布原生注释并回读核对。
已有实例使用原安装的迁移 Secret 显式同步。预览和应用都核对实例绑定、当前结构、说明覆盖及对象所有者，
只向所属域内有文字差异的对象写入注释。

```sh
python -m scripts.operations.database_descriptions sync --store conversation --application-migration-profile /private/migration.json
python -m scripts.operations.database_descriptions sync --store conversation --application-migration-profile /private/migration.json --apply
```

迁移身份仅用于 `sync`。提交后的独立只读检查仍使用 `--application-reader-profile`；说明同步不改变权限、
结构登记或业务行。知识安装的初建与当前目录核验也通过同一说明同步函数发布，并返回说明摘要和实际变更数。

`not_verified` 表示尚未取得可信现场观察，`uninitialized` 表示尚未初始化，
`structure_drift` 表示结构偏离当前定义；说明的缺失、悬空和文字差异另外报告。
应用现场检查同样保留原生注释差异：缺失、空白及过时文字均报告 `different`，`check` 返回非零；
这项只读检查不会把资源中的文字写回数据库。
离线 PostgreSQL 检查验证交付资源及预期目录身份，完整子对象覆盖必须通过现场目录核验。

## 维护与回滚

新增、改名或删除对象时，在所属模块说明 JSON 中更新完整身份、真实语义及定义与读写来源，
并复核来源、空值、状态条件、单位、关联和摘要范围。不要把 DDL、类型、索引组成或权限清单
复制到语义资源中；自动派生对象通过所属约束或字段解释。说明修订不改变业务结构身份。

完整参考从仓库读取工作台、应用与知识库的定义及说明资源。工作台服务端随正式 wheel 安装。
以下命令在仓库根执行，先从布局声明设置当前终端的
Python 导入根；本地准出入口已自动完成这一准备。

```powershell
$env:PYTHONPATH = (uv run python -B -m scripts.common.validation_targets --pythonpath) -join [IO.Path]::PathSeparator
uv run python -B -m scripts.docs.sync_database_descriptions --write
uv run python -B -m scripts.docs.sync_database_descriptions --check
uv run python -B -m scripts.docs.sync_repository_responsibilities --write
```

[参考页生成器](../../scripts/docs/sync_database_descriptions.py)从[应用安装清单](../../scripts/operations/application_schema.py)取得结构语句。
知识库从[当前基线分片](../../src/knowledge_base/adapters/postgres/baseline_resources.py)摘录顶层建表、改表、索引、策略及触发器语句。
以外层分号分隔相邻语句，允许行首缩进和分号后的 `--` 注释。引号、美元符号界定的函数体和注释中的分号不分句。
摘录按表归类，建表名称与表说明须对应。引入动态 SQL、多对象语句或新的引号、注释写法时，需核对[摘录范围和分句样例](../../tests/unit/docs/test_database_reference.py)。
字典不自行推断执行后的目录，也不解析语义资源中的文字来决定权限。

本地检查会比对说明的来源和生成结果，并检查无需联网即可列出的 Qdrant 对象。要确认 PostgreSQL 应有的结构标识，请使用运维 CLI 的 `check` 命令。
安装时自动同步说明和手动同步说明，使用同一套差异比较和写入后回读逻辑。

同步前将原生注释和 Qdrant 项目 metadata 快照保存在仓库外，绑定实例、源码、结构身份和说明
摘要。PostgreSQL 同步失败按事务回滚；Qdrant 按回执逐集合核验。需要回退说明时，使用同一实例
和结构身份的快照恢复元数据，再核对说明差异；不得用结构重建或业务数据回放代替元数据恢复。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- [application\_operations.md](application_operations.md) — PostgreSQL 应用运维对象说明
- [conversation.md](conversation.md) — PostgreSQL 会话与任务对象说明
- [postgres.md](postgres.md) — PostgreSQL 知识目录与控制对象说明
- [qdrant.md](qdrant.md) — Qdrant 检索与凭据控制对象说明
- [workbench\_accounts.md](workbench_accounts.md) — PostgreSQL 工作台账户对象说明
- [workbench\_ocr.md](workbench_ocr.md) — PostgreSQL 图片 OCR对象说明
- [workbench\_uploads.md](workbench_uploads.md) — PostgreSQL 上传暂存对象说明

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
