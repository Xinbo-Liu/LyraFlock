# 知识空间、构建和证据

一条知识库引用是怎样关联到原始资料的？从资料来源和文件出发，可以查到对应的知识版本、构建记录和证据单元。目录标识、访问权限和索引位置分别解决不同的问题。

[数据域](overview.md) · [向量和对象存储](vector_storage.md) · [知识问答模块](../module_design/knowledge.md) · [现行合同](../knowledge_base/contract/README.md)

知识库使用一套独立的 PostgreSQL 数据库。`kb_catalog` 记录资料和可查证的内容身份，`kb_control` 记录权限、命令、构建、发布与处理义务。以下按写入路径组织表。每个表名链接到字段、约束、索引、策略及实际定义来源。发布、评测与清退的配套记录见[控制流程](knowledge_control.md)。

## ER-08 空间、资料与访问

```mermaid
flowchart TD
    A["acl_policy"] --> S["space_registry"]
    O["operation"] --> S
    P["import_package"] --> O
    V["source_version"] --> P
    V --> U["source"]
    U -->|来源所指版本| V
    B["source_object"] --> V
    D["document_parse_result"] --> B
    C["canonical_document"] --> D
    M["material"] --> C
    M --> V
    L["material_acl_binding"] --> M
    L --> A
    X["access_change"] --> S
```

图示选取关键外键。一个空间可以组织多项来源。一份来源有多个不可变版本，一个版本可以包含多个原始文件。构建输入还需要权利、访问和当前性事实。原件存在、可编辑目录、可读材料和可发布版本是不同的判断。

### 组织与访问修订

- [`space_registry`](../database_descriptions/postgres.md#kb_controlspace_registry) 是组织、受众、用途和当前访问修订的入口。活动映射的部分唯一索引区分公开和组织私有范围。当前绑定、待决修改和已关闭状态分开。查询从当前作用域开始，不能按前端首选值直接决定实际空间。
- [`acl_policy`](../database_descriptions/postgres.md#kb_controlacl_policy) 按空间和版本持有访问策略。[`material_acl_binding`](../database_descriptions/postgres.md#kb_catalogmaterial_acl_binding) 将材料与具体策略版本和访问修订关联，变更随治理操作提交。读取时按当下身份、条件与有效期评估。只知道材料标识无法读取正文。
- [`access_change`](../database_descriptions/postgres.md#kb_controlaccess_change) 保存变更的规范原始字节和摘要。触发器建立远端副本任务，重放使用原始字节。应用侧还按[撤权修订](conversations.md#审计和删除)阻止迟到写入。
- [管理命令](../../src/knowledge_base/adapters/postgres/baseline/21_control_administrative_commands.sql)和[授权与删除](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)是确认事务边界的入口。授权改变后，旧脚注和结果需要重新核验，不能等待向量索引全部清理完才阻止访问。

### 导入与目录

[导入适配器](../../src/knowledge_base/adapters/postgres/import_catalog.py)和[提交函数](../../src/knowledge_base/adapters/postgres/baseline/24_control_import_commit.sql)把受控包转换为持久目录。写入方使用受理和领取身份。查询由受权的投影与读端口完成。

1. [`import_package`](../database_descriptions/postgres.md#kb_catalogimport_package) 记录包的清单、对象个数、体积和处理身份。处理中的操作、领取和终态操作有独立唯一条件。拒绝、可恢复失败、终止和接受分别记录。[`import_cleanup_wait`](../database_descriptions/postgres.md#kb_controlimport_cleanup_wait) 记录与同内容清理的依赖，避免在清退中重复发布。
2. [`source`](../database_descriptions/postgres.md#kb_catalogsource) 是长期来源身份。可读、回收和撤权分别处理。回收截止索引支持到期清理。[`source_version`](../database_descriptions/postgres.md#kb_catalogsource_version) 固定来源、权利依据、确认事实、有效期和版本关系。更正或替代需要显式关系，永久撤权的旧版本不能靠重新上传同名文件恢复。
3. [`source_object`](../database_descriptions/postgres.md#kb_catalogsource_object) 是版本下的原件目录，记录路径、文件名、内容身份和字节数。内容查重与对象回收可以走不同索引。[`malware_scan_result`](../database_descriptions/postgres.md#kb_catalogmalware_scan_result) 记录对实际输入的扫描结果。扫描出错、超时或不可判断不能作为通过依据。
4. [`document_parse_result`](../database_descriptions/postgres.md#kb_catalogdocument_parse_result) 记录解析器、输入输出身份、资源使用与限制。[`canonical_document`](../database_descriptions/postgres.md#kb_catalogcanonical_document) 关联解析结果、规范正文引用和结构摘要。原始字节与规范字节分别受控，正文不由目录行直接交付。
5. [`material`](../database_descriptions/postgres.md#kb_catalogmaterial) 为可定位的材料单元，保留来源、规范文档、内容和定位。节点顺序索引支持分析分页。[`identifier_alias`](../database_descriptions/postgres.md#kb_catalogidentifier_alias) 用于显式标识查找。同号资料允许有多个授权候选，读取还要核对来源版本和材料权限。

## ER-09 版本、构建尝试与证据

```mermaid
flowchart TB
    K["knowledge_version"] -->|空间| S["space_registry"]
    S -->|当前版本| K
    B["build_attempt"] -->|目标版本| K
    K -->|采用的尝试| B
    R["retrieval_manifest"] --> B
    B -->|收尾清单| R
    F["file_evidence_member"] -->|发布与原始尝试| B
    E["evidence_unit"] --> B
    E --> M["material"]
    P["file_point_receipt"] --> F
    P -->|原始点| E
    R ==>|集合与点清单| Q[("Qdrant")]
```

- [`knowledge_version`](../database_descriptions/postgres.md#kb_controlknowledge_version) 记录知识版本的状态、修订和采用的构建。[`build_attempt`](../database_descriptions/postgres.md#kb_controlbuild_attempt) 记录一次实际尝试的所有者、工作器身份、领取时限、集合、写凭据与终结依据。部分唯一索引限制活动尝试。采用的尝试必须属于该版本，循环外键的延迟检查与列序见[关系详解](../database_descriptions/README.md#资料导入从上传交接到可查询证据)。
- [`freshness_snapshot`](../database_descriptions/postgres.md#kb_catalogfreshness_snapshot) 固定评估时刻、输入版本集合、替代关系和有效截止。过期后需要重新判断。[`evidence_unit`](../database_descriptions/postgres.md#kb_catalogevidence_unit) 保存材料、段落与字节位置、分词范围、来源关联和写入摘要。按版本清单核验以及按内容对象跟踪引用有各自的索引。
- [`file_evidence_member`](../database_descriptions/postgres.md#kb_catalogfile_evidence_member) 把本次文件成员固定到来源版本、当前构建与原封存构建。按原尝试索引可追溯复用。[`file_point_receipt`](../database_descriptions/postgres.md#kb_catalogfile_point_receipt) 保存复用时本发布的向量点写入摘要。缺失当前回执不可套用旧摘要。只有该成员下的回执随成员物理删除级联。
- [`retrieval_manifest`](../database_descriptions/postgres.md#kb_catalogretrieval_manifest) 记录可检索证据、不可检索片段、集合模式及点清单等摘要。[构建收尾](../../src/knowledge_base/adapters/postgres/build_finalization.py)将实际集合和采用尝试对应起来。目录完成与启用分别提交，失败的构建不能靠改状态成为当前版本。

### 从目录到只读投影

下列只读视图返回哪些字段，请查阅[视图定义](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。也可以在字典中搜索完整的 `schema.view.column`。视图的查询结果不会作为独立记录长期保存。

- [`kb_control.query_space_access_v1`](../database_descriptions/postgres.md#kb_controlquery_space_access_v1) 供查询检查空间与访问事实。[`kb_catalog.query_retrieval_metadata_v1`](../database_descriptions/postgres.md#kb_catalogquery_retrieval_metadata_v1) 和 [`kb_catalog.query_evidence_metadata_v1`](../database_descriptions/postgres.md#kb_catalogquery_evidence_metadata_v1) 提供检索与证据元数据。
- [`kb_catalog.published_file_evidence_v1`](../database_descriptions/postgres.md#kb_catalogpublished_file_evidence_v1) 按本发布重新形成证据身份与关联，保留原始点。[`kb_catalog.query_file_evidence_v1`](../database_descriptions/postgres.md#kb_catalogquery_file_evidence_v1) 再连接材料与来源版本形成可回读的证据。
- [`kb_catalog.query_document_directory_v1`](../database_descriptions/postgres.md#kb_catalogquery_document_directory_v1) 支撑文档目录定位。[`kb_catalog.backup_source_members_v1`](../database_descriptions/postgres.md#kb_catalogbackup_source_members_v1) 用于备份来源成员核查。权限边界仍由[角色和函数授权](../../src/knowledge_base/adapters/postgres/baseline/70_schema_and_function_privileges.sql)与[授权补充](../../src/knowledge_base/adapters/postgres/baseline/71_authorization_privileges.sql)决定。

### 从哪里排查

先用操作号查[控制流程](knowledge_control.md)，确认导入是否受理。再看来源和版本是否可读、是否进入目标构建、构建是否已有清单、是否被当前空间采用。最后核对访问修订、查询范围和实际检索。只凭任一阶段成功不能判定最终答案应有引文。
