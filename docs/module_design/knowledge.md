# M07 从导入资料到可核对的引用

想知道智能体的回答依据哪份资料？先看文件的哪个版本已发布，再查本轮能访问哪些资料、检索到了哪些内容，以及系统如何处理冲突并标注引用。打开历史回答中的原文时，系统会重新检查当前权限。如果文件只用于一条消息，请先看[会话附件的读取条件](conversation.md#附件何时可以读取)。

[模块导航](../README.md#核心模块) · [知识库专项](../knowledge_base/README.md) · [查询合同](../knowledge_base/contract/specifications/query_and_answers.md) · [证据数据](../database_design/knowledge.md)

一份资料要能用于回答，必须先进入允许使用的版本，当次查询还要在用户的授权范围内取得足够证据。排障时把问题拆成三个阶段，分别检查发布事实、检索候选和回答所用的原文。

## 资料怎样进入活动版本

1. [上传交接](storage.md#从字节到可引用内容)完成后，导入程序会处理原文件、解析内容，并检查完整性和受限内容。导入包的 `accepted` 状态表示处理结果已经写入目录。要知道是否还需确认、是否符合权利要求，以及谁能访问，请继续查看相应的来源版本。导入失败时，请用原操作标识追踪，避免只凭文件名再次导入。
2. [发布编排](../../src/knowledge_base/application/publication.py)从空间规则和资料例外生成草稿。提交确认时重查操作者、策略修订和请求身份。其他窗口已改动规则时应重新读取，避免按旧草稿覆盖当前权限。
3. [构建](../../src/knowledge_base/application/build)固定本次输入，生成分段、证据位置以及[词法和稠密索引](../database_design/vector_storage.md)。独立收尾检查原件、点回执与采用范围。只有通过收尾的尝试才能被版本采用。启用条件满足后，读者才会从活动指针看到新版本。
4. 更新资料时对照[发布状态机](../database_design/knowledge_control.md#发布一组资料)区分新版本未启用、来源回收、永久撤权和后台物理删除。可恢复的回收不能解除永久撤权。应用历史中保留来源标识也不能使旧版本重新可读。

## 查询如何取得证据

排查“没有查到资料”时，先确认请求是否已发出，再看检索结果能否用于作答。

1. [工具目录](../../src/app/application/tasks/tools.py)按任务的知识库设置、空间和当前权限筛选可用操作。用户选定的文件和角色限制只能缩小可查范围。工具出现在目录中，不代表已经发起查询。
2. [任务适配器](../../src/app/application/tasks/knowledge_adapter.py)传入选材范围、原会话和用户消息标识，并提供读取当前权限的函数。[知识工具](../../src/knowledge_base/application/agent_tools/tools.py)检查参数和选材范围后，调用这个函数取得访问快照，再核对知识范围和空间。
3. `knowledge.search` 还要求 `conversation_id` 和 `user_message_id` 都符合 [SafeRef 格式](../../src/agent_contracts/foundation/references.py)。缺少任一标识或格式无效时，工具返回 `rejected` 和 `invalid_query_correlation`，不会登记外部查询，也不会调用检索服务。此时任务中仍可能有工具步骤。关联标识用于确定请求的来历，不能授予资料访问权。

标识有效时，工具将它们原样写入[检索请求](../../src/agent_contracts/knowledge/query_request.py)。下图展示任务工具发起查询后的主要路径。

```mermaid
sequenceDiagram
    participant T as 知识检索工具
    participant Q as 查询核心
    participant P as PostgreSQL 目录
    participant I as 混合检索
    participant B as 受控内容存储
    T->>Q: 关联标识、访问快照、问题、资料范围和截止时间
    Q->>P: 预检活动版本与访问修订
    P-->>Q: 可用版本、集合和治理事实
    alt 恰有一个规范标识
        Q->>P: 读取范围内的别名候选
    else 普通文本或多个不同标识
        Q->>I: 词法与稠密召回
        I-->>Q: 候选身份及排名
        Q->>P: 核对点、证据和所属材料
    end
    Q->>Q: 核权、检查冲突与读取边界
    opt 存在可读取的证据
        Q->>B: 按已授权绑定读取内容
        B-->>Q: 对照摘要和位置的原文
    end
    Q->>P: 复核本次计划仍然有效
    Q-->>T: 检索结果和可选的来源依据
    T->>T: 核对结果是否对应本次请求
    opt 结果带有来源依据
        T->>Q: 使用本次访问快照复核来源权限
        Q-->>T: 返回核验结果
    end
```

[查询核心](../../src/knowledge_base/application/query/core.py)可能在读取正文前就发现预检失败、超时或来源绑定损坏。工具只把通过核验的证据交给任务使用。交付答案、按文件阅读或打开历史引用时，系统还会分别核对权限。

### 精确标识、混合检索与指定文件

- [路由与融合](../../src/knowledge_base/application/query/retrieval.py)按**去重后**的规范标识数分流。恰好一个时读别名。多个可用文档共用同一编号时只列允许看到的候选，用户确认后再取内容。没有合格文档时报告未命中，不隐式换成另一个编号。
- 混合路径的[索引适配器](../../src/knowledge_base/adapters/qdrant/query.py)提供两路结果。融合函数每路最多接收 50 项。同一路的重复证据、跨通道的身份冲突或超出 [-1, 1] 的稠密分数会触发完整性错误。排序对出现的通道累加 `1 / (60 + 排名)`，用分数精确比较。并列时依次取最好名次、该名次的词法通道优先、UUID 字节顺序。只取前 20 个候选进入后续核验。
- 用户指定文件时先查[授权目录](../../src/knowledge_base/README.md#目录投影与文档读取)。在规范化后依次按完整名称、去扩展名和前缀匹配。重名交给用户选择。选中一个原文件不自动带入同来源的其他文件。文件名不参与拼接本机路径。

### 为什么有命中仍可能没有回答

[授权上下文](../../src/knowledge_base/application/query/authorization.py)约束能读取哪些内容。[证据装包](../../src/knowledge_base/application/query/packing.py)受边界和预算限制，查询还要判断证据是否充分、冲突各方是否有可用原文。候选排名只决定检查顺序。冲突未解决时应保留限制，不能任选一项。授权或目录不可用时返回明确的不可用原因，和正常未找到证据分开处理。

[来源身份](../database_design/json_contracts.md#知识来源与引用身份)保留可见范围、版本、证据位置与策略。[行内出处](../../src/app/application/answers/inline_sources.py)把陈述绑定到本轮已读片段。指定资料的结构化陈述采用连续原句或[可核读数](../../src/app/application/answers/quantities.py)。对象、明示字段、限定、单位和值须在同条依据中对应。程序不从问句中的语气或行业词汇猜字段。

[表格依据](../../src/app/application/answers/table_evidence.py)按同一版本和行选择真实单元格。检索可能只返回一行，补读可能引用整张表。两次读取的原行字节范围、摘要、原格和授权一致时，使用最新引用。材料、版本、访问修订或原格冲突时，不能拼接回执。

智能体按问题选列，平台按地址展示原格和同列参照。[选列核验](../../src/app/application/answers/table_fields.py)按当前对象和分句核对用户点名的列。同一处“采样时长”只匹配完整字段，另问“时长和采样时长”才需要两列。“只要”限定交付范围，“不要”或“不需要”点名的列不得作为结果返回。普通问法仍允许附带其他列。可选项和假设中的字段不作为必答项。

用户无需照抄表头。整行和部分列都要核验对象、明确指定的列与计量单位，不能借用邻列的同值或单位。可用真实单元格地址或带单位的完整表头区分同名列。坐标和名称相冲突时需要确认。因表头重名、缺失或读数相同而无法区分候选列时，保留可核对的摘录，提示需要确认的列。摘录能证明原格内容，选列是否切合问题仍需结合语境判断。

[直传 XLSX 附件](../../src/app/application/answers/attachment_table.py)在答复和文档中仍按格引用。原件读取器用 `row_context` 记录未合并工作表中首个文本行的行号和对齐列数。首行只作同列参照。采用的记录和参照行须来自同一版、同一工作表，能按原始地址读全。指定选列范围却缺少这些依据时，请补读或说明限制。不能拼接其他版本或用图像解读替代原格。

选行工具按 `rows.序号.citation_id` 或 `rows.序号.cells` 定位错误，只提供当前可选引用与地址。每次重读都要重新核验。相同授权与版本下，只换编号、调整地址顺序或多读无关记录不会重置同一选格错误的纠错次数。

首次取得引用前，模型看不到按引用号读取的参数。目录只能定位文件。模型从目录中看到可供筛选的来源编号和版本说明。原始回执保留版本编号和正文对象编号，不能用它们替代来源编号。没有历史、委派或显式选择时，工具参数会在容量允许的范围内列出本轮已见的来源编号。

重选原文时，可以略过首次读取前只含目录指针的成功回执和没有带回资料的参数错误。修正引文时，已被替代的空确认和不含取材事实的声明字段反馈也不参与取材。原始回执仍用于授权、审计、拒绝计数和引用编号。权限拒绝、来源冲突、读取限制和必须披露的信息不能跳过。

逐字引文必须同时出现在原文和对应正文中。仅需摘录时，智能体在 `task.prepare_answer` 设置 `quotes_only=true`。整条摘录选 `citation_ids`，连续节选用 `direct_quotes`。平台从本轮成功回执核对原文，生成引用编号，按来源定位显示已有页码。摘要、表格行、视觉解读或指向不同内容的同号记录不能充当整条原文。

解释和计算仍须提供正文。拟稿时可使用所选来源提供的短脚注。平台把标记还原为原始引用，再逐一核对引文、位置和计算依据。短脚注不能选择另一份资料。校验失败时，[回答校验](../../src/app/application/tasks/runtime_answers.py)返回具体原因。补证或改稿后重新核对，不能省掉错引再将剩余内容直接当作完整回答。原文匹配无法独立证明自由转述的语义。

## 追问和原页

先确定页面显示的是哪一轮回答。以下路径均相对于[工作台 API](../../src/business_workbench/openapi.json)。

- **查一条消息的引用**　`GET /conversations/{conversation_id}/messages/{message_id}/citations` 按[原消息记录](../../src/app/application/conversation/queries.py)查找第一张同时包含任务标识和轮次的卡片，再读取该轮的引用。没有关联轮次时返回空列表。权限不足时会报错。
- **查重试后的回答**　[聊天中的任务卡片](../../frontend/src/tasks/useTask.ts)在当前消息仍是任务最新消息时跟随新轮次。用 `GET /tasks/{task_ref}/rounds/{round_number}` 读取实际显示的轮次。[回答组件](../../frontend/src/tasks/TaskResult.tsx)按每项输出采用的引用编号展示出处。原消息的引用数为零，不能据此判断新一轮没有引用。
- **查原文是否仍可读**　[历史授权检查](../../src/knowledge_base/application/query/reauthorization.py)核对原始资料及版本，同名新文件不能代替原件。工作台重读会话时，会对因权限不足或任务不存在而无法显示的单条回答给出提示。还要分别检查原轮次、引用和原件的访问结果。

验证单份资料撤权时，保留另一份已授权资料作对照。等权限变更完成、目录恢复可用后，用普通成员账号刷新旧会话和任务，尝试打开两份资料的原版本，再在新会话中分别提问。已撤资料应无法读取，也不能成为新回答的依据。保留的资料仍应可用。仅凭目录暂不可用或模型超时，无法判断撤权是否生效。

修改检索前，请对照[工具请求与回执](../../tests/unit/knowledge_base/agent_tools/test_query_tools.py)、[查询准入](../../tests/unit/knowledge_base/query/test_application_query_gate.py)、[融合排序](../../tests/unit/knowledge_base/query/test_rrf_decimal_context.py)、[绑定验证](../../tests/unit/knowledge_base/query/test_query_binding_verification.py)、[文档证据](../../tests/unit/knowledge_base/query/test_query_document_evidence.py)和[会话引用](../../tests/integration/tasks/test_conversation_citations.py)用例。现场的解析、嵌入、回答质量和原页可用性仍需实际验证。
