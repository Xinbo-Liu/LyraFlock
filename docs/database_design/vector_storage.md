# Qdrant 与内容对象的关系

构建时写入的向量，怎样对应到查询时读出的原文？下面沿 Qdrant 集合、向量、数据点和内容对象的关联，说明如何检查不同存储系统中的记录是否一致。

[数据库设计](overview.md) · [Qdrant 对象字典](../database_descriptions/qdrant.md) · [构建证据](knowledge.md#er-09-版本构建尝试与证据)

## 三类身份

**原文对象**　系统用内容摘要和受控的对象引用定位原文。[内容发布登记](../../src/knowledge_base/adapters/postgres/cas_publication.py)先确定有哪些成员、它们处于何种保护状态。发布者须确认请求已被接收，才能写入内容。此后是采用、放弃还是回收该对象，取决于相应的控制状态。

**证据身份**来自知识版本、已采用构建、来源、材料和位置。原始证据与复用到新发布的证据可能共享分段内容，仍需区分本次发布身份和原始点引用。回读应按当前投影对照实际写入摘要。

**索引点**服务于候选检索。集合与点由已授权计划和版本绑定决定。浏览器不能指定任意集合名、请求凭据或根据点标识下载正文。

## 集合模式与写入条件

[集合模式](../../src/knowledge_base/adapters/qdrant/collection_schema.py)与[嵌入配置](../../src/knowledge_base/adapters/embedding_profile.py)共同决定兼容条件。[实例选择](../../src/knowledge_base/adapters/embedding_instance.py)核对安装环境并读取进程固定的实例，未单独选定时使用随包配置。变更嵌入模型时不能只把地址指向一个返回向量的新服务，须核对向量维度、距离、输入约定及构建所采用的配置身份。

- 稠密通道 `dense` 使用配置指定的维度与距离，数据类型为 `float32`。稀疏通道 `lexical_bm25` 在查询侧启用 `idf`。文档侧不预乘同一份逆文档频率。HNSW 与量化参数以批准模式为准，实际服务端针对向量的局部覆盖也会参与核对。
- 点元数据含 `material_ref`、`source_ref` 和五种摘要，分别表示单元身份、稠密输入、词法输入、必要关系和点写入。前两个引用建立关键词索引。元数据不能代替访问策略，也不需要保存原文和模型密钥。
- 凭据控制集合只使用 `credential_ref`、`attempt_ref` 和 `state`，没有检索向量或元数据索引。其点标识是凭据引用。实际凭据由受控服务保管。撤销动作需要独立确认，不能只依赖任务退出。

## 构建和查询怎样对上

1. [构建执行器](../../src/knowledge_base/application/build/vector_index_attempt.py)按已领取的尝试选择集合和写入范围。[点协议](../../src/knowledge_base/adapters/qdrant/point_protocol.py)负责向量表示、身份与回读校验。写入、读取、复用要使用相同规则。
2. 构建进行中允许存在未采用的成员。收尾由[独立校验](../../src/knowledge_base/application/build/finalization.py)重新形成清单，检查正文与向量证据、写权限撤销和清理结果。通过后才能采用构建，是否对读者生效还取决于版本启用。
3. [查询适配器](../../src/knowledge_base/adapters/qdrant/query.py)根据查询计划读取稠密与词法通道，限定返回字段。候选还需与 PostgreSQL 证据目录、来源、点回执和当前可用范围比对。不同通道对同一单元给出不一致的身份时，不能只取分数高的一份。
4. 删除或停用先改变读取资格。后台对集合、凭据和内容对象分类清理，记录独立回执。备份恢复时先匹配应用和知识代次、采用的版本、集合及原件快照。一个可连通的旧集合不能代替这次恢复所需的配套集合。

**排查顺序**　先确认查询路由是否会访问向量服务，再核对嵌入配置、绑定的构建与集合、模式和元数据、材料授权以及正文可读状态。参考[向量构建](../../tests/unit/knowledge_base/build/test_vector_index_build_attempt.py)、[嵌入配置](../../tests/unit/knowledge_base/query/test_embedding_profile.py)和[查询绑定](../../tests/unit/knowledge_base/query/test_query_binding_verification.py)。
