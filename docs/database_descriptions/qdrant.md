<!-- GENERATED: scripts.docs.sync_database_descriptions; DO NOT EDIT -->

# Qdrant 检索与凭据控制对象说明

使用 `show --store qdrant <完整身份>` 查询下列对象。连接实例的参数和权限见
[现场检查和同步](README.md#现场检查和同步)。

说明摘要：`sha256:7f5cd335fdc90c4873a781861aaf83c30c16d30528677b76ca8caf03a5a08804`。已登记对象：16。

## 索引

### `retrieval.material_ref`

材料引用的 keyword payload 索引，为已授权材料过滤提供查询路径；不扩大调用者可检索的材料集合。

定义与读写实现：[collection_schema.py · QDRANT_PAYLOAD_INDEX_FIELDS_V1](../../src/knowledge_base/adapters/qdrant/collection_schema.py#L14)。

### `retrieval.source_ref`

来源引用的 keyword payload 索引，用于来源筛选与按来源清理点；索引自身不持有来源内容。

定义与读写实现：[collection_schema.py · QDRANT_PAYLOAD_INDEX_FIELDS_V1](../../src/knowledge_base/adapters/qdrant/collection_schema.py#L14)。

## 集合模板

### `credentials`

构建写凭据的控制标记集合，不配置检索向量。每个点以 credential_ref 为点 ID，记录凭据所属尝试和控制状态，供凭据生命周期任务及独立观察确认；不存放 API key 秘密值。

定义与读写实现：[qdrant_control_once.py · _ensure_credential_collection_v1](../../src/knowledge_base/workers/qdrant_control_once.py#L469)；[qdrant_control_once.py · _write_credential_marker_v1](../../src/knowledge_base/workers/qdrant_control_once.py#L480)。

### `retrieval`

知识版本一次构建尝试的混合检索集合。控制任务创建集合，持有本尝试写凭据的构建者写入。控制面核对清单和集合模式后才允许发布，查询只检索已授权的材料。集合名及所属尝试以 PostgreSQL 记录为准，匹配名称前缀仍须核对该记录。

定义与读写实现：[qdrant_control_once.py](../../src/knowledge_base/workers/qdrant_control_once.py)；[collection_schema.py](../../src/knowledge_base/adapters/qdrant/collection_schema.py)。

## 命名向量

### `retrieval.dense`

证据单元稠密检索向量。由锁定嵌入模型对规范稠密输入计算，以余弦相似度查询；维度、数据类型及构建参数由批准集合模式决定。说明修订不重新嵌入或改变模式摘要。

定义与读写实现：[collection_schema.py · expected_collection_schema_v1](../../src/knowledge_base/adapters/qdrant/collection_schema.py#L23)；[vector_build.py](../../src/knowledge_base/domain/build/vector_build.py)。

### `retrieval.lexical_bm25`

证据单元词法稀疏向量。使用固定多语言分词及英文词干规则生成 BM25 文档权重，集合在查询时应用 IDF；查询与写入必须使用同一组词法选项，文档向量本身不含逆文档频率。

定义与读写实现：[collection_schema.py · fixed_bm25_options_v1](../../src/knowledge_base/adapters/qdrant/collection_schema.py#L147)。

## 点元数据

### `credentials.attempt_ref`

该写凭据绑定的构建尝试引用；控制任务在创建或更新标记时同时写入，用于拒绝跨尝试误用。

定义与读写实现：[qdrant_control_once.py · _write_credential_marker_v1](../../src/knowledge_base/workers/qdrant_control_once.py#L480)。

### `credentials.credential_ref`

受控构建凭据的公开引用，同时作为控制点 ID。来自控制任务绑定，不是 Qdrant API key，也不能据此取得凭据。

定义与读写实现：[qdrant_control_once.py · _write_credential_marker_v1](../../src/knowledge_base/workers/qdrant_control_once.py#L480)。

### `credentials.state`

控制任务写入的凭据生命周期状态，独立观察据此确认本次授权或撤销操作。合法值和状态推进由凭据控制实现限定，不由 metadata 或点标记单独授予写权限。

定义与读写实现：[qdrant_control_once.py · _write_credential_marker_v1](../../src/knowledge_base/workers/qdrant_control_once.py#L480)。

### `retrieval.dense_input_digest`

无查询指令前缀的文档检索正文 UTF-8 字节的 SHA-256。表格使用表格检索投影，表格片段使用检索正文，其他单元使用单元正文；与实际提交嵌入的文本核对。以 sha256: 加 64 位十六进制文本保存，不是原始文件摘要。

定义与读写实现：[vector_index_attempt.py](../../src/knowledge_base/application/build/vector_index_attempt.py)；[qdrant_build_writer.py](../../src/knowledge_base/adapters/build/qdrant_build_writer.py)。

### `retrieval.lexical_input_digest`

生成 BM25 文档向量的检索正文 UTF-8 字节的 SHA-256，以 sha256: 加 64 位十六进制文本保存。当前写入流程两通道共用同一正文，所以与 dense_input_digest 相同；摘要本身不覆盖词法模型选项或实际稀疏权重。

定义与读写实现：[vector_index_attempt.py](../../src/knowledge_base/application/build/vector_index_attempt.py)；[qdrant_build_writer.py](../../src/knowledge_base/adapters/build/qdrant_build_writer.py)。

### `retrieval.material_ref`

该证据单元所属材料引用；来自构建输入的材料身份，用于按 PostgreSQL 已授权材料闭集过滤候选点。点内引用本身不授予访问权限。

定义与读写实现：[vector_build.py](../../src/knowledge_base/domain/build/vector_build.py)；[collection_schema.py](../../src/knowledge_base/adapters/qdrant/collection_schema.py)。

### `retrieval.point_write_digest`

实际点写入身份的 SHA-256，算法域 qdrant_evidence_point_write_v2 顺序绑定证据单元、材料和来源 UUID、单元身份/稠密输入/词法输入/必需关联的原始摘要、稠密 float32 向量字节、词法模型与选项摘要。观察者按回读值重算，不信任 payload 自述；不直接散列稀疏权重，也不包含集合 metadata。

定义与读写实现：[vector_index_attempt.py](../../src/knowledge_base/application/build/vector_index_attempt.py)；[qdrant_build_writer.py](../../src/knowledge_base/adapters/build/qdrant_build_writer.py)。

### `retrieval.required_relations_digest`

单元必须共同使用的关联身份摘要；当前算法对固定域、构建输入摘要和材料 UUID 二进制顺序拼接后计算 SHA-256，以 sha256: 加 64 位十六进制文本保存。它绑定批准构建输入与材料，不能解释成任意关联 JSON 或点 payload 的整包摘要。

定义与读写实现：[vector_index_attempt.py](../../src/knowledge_base/application/build/vector_index_attempt.py)；[qdrant_build_writer.py](../../src/knowledge_base/adapters/build/qdrant_build_writer.py)。

### `retrieval.source_ref`

该证据单元所属来源引用；从材料及来源版本的权威关联取得。用于来源过滤和删除定位，不保存来源正文或凭据。

定义与读写实现：[vector_build.py](../../src/knowledge_base/domain/build/vector_build.py)；[collection_schema.py](../../src/knowledge_base/adapters/qdrant/collection_schema.py)。

### `retrieval.unit_identity_digest`

证据单元完整元数据身份的 SHA-256，按 knowledge_evidence_unit_identity_v3 的固定二进制域计算：知识版本、尝试、材料、父单元（无父时为全零 UUID）、序号、单元类别、稳定定位与父定位、token 及字节区间、内容对象引用、内容摘要、必需关联摘要和 token 数。正文摘要不能代替该身份；以 sha256: 加 64 位十六进制文本写入 payload。

定义与读写实现：[vector_index_attempt.py](../../src/knowledge_base/application/build/vector_index_attempt.py)；[qdrant_build_writer.py](../../src/knowledge_base/adapters/build/qdrant_build_writer.py)。
