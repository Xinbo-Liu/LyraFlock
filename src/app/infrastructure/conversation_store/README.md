# 会话与任务 PostgreSQL 存储

会话仓储在 `app_core` 中维护会话、消息、事实记录、幂等信息、请求租约和业务审计。[任务仓储](../task_store/store.py)在同一数据库事务中保存任务、轮次、步骤、对追问的回复和流式正文。
组装服务时，系统会提供 `PostgresDatabase`。调用方只需通过接口传入业务数据，连接字符串和文件路径由组装服务的代码处理。

`PostgresConversationStore`、`PostgresTaskStore` 和 `PostgresRequestGovernanceStore` 的数据库操作均为异步。
构造过程不访问网络。仓储独立启动时核对受管版本、实际 catalog 指纹和存储代次。
应用与评测中的会话、任务和限流共用一个核心连接池，由会话仓储一次核验结构及业务元数据，启动时仅读取目录与元数据。
应用的任务服务随后恢复可调度任务。迁移角色通过 [核心结构](../app_schema.py) 的 `POSTGRES_DDL` 首次安装会话与任务共用的 `app_core` 结构。
完整会话、最近消息窗口和恢复候选共用[会话行映射](row_mapping.py)，按同一规则解读创建时固定的知识范围。
候选发布与恢复还会[校验完整数据](validation.py)，包括时间关系、审计绑定和附件原件。

## 数据与事务边界

会话以 `authorization_space_ref` 隔离；任务以认证来源、可信授权空间和主体共同隔离。
跨归属、缺失及已删除记录保持相同不可见语义。会话和消息的创建时间、请求租约期限使用 UTC 整数微秒。
附件到期时间使用带时区的 PostgreSQL 时间戳。业务快照中的规范 JSON 时间、摘要和原始 JSON 文本不重新编码为 JSONB。
JSON 投影在数据库内移除正文，保留原始嵌套表示；任务安全元数据只删除 `metadata.history`，
保留原会话和继承来源绑定，不能因此丢失后续撤权定位。

不存在的会话、任务和请求键先使用事务级身份锁；已有记录继续取得行锁并检查 revision/CAS。
会话可见性检查仅读取创建、更新、删除时间和提交序号。软删除、恢复及消息冻结直接使用加行锁时取得的状态。
锁序为资料投影 guard、会话、任务请求键、任务，涉及多个会话时按归属与会话引用排序。
消息预占在会话锁后锁定当前幂等行，请求侧只清理当前键；后台批量维护先清理请求治理状态，再处理幂等记录。
预占和状态查询只在请求摘要匹配且状态已完成时回读原回执。已有外呼和冻结计划用存在标记判定，追加外呼时才读取原派发清单。
消息写入、任务受理与幂等绑定复用同一异步连接；外呼、模型和工具不进入数据库事务。
任务步骤与正文事件使用行锁下的业务序号，回滚不会消耗序号；限流事件的内部代理键可以有间隙。
业务审计与作业受理审计通过同一引用占用表和触发器保证跨表唯一。

普通读取使用短暂的只读一致快照，不获取阻断写入的全局锁。资料清理采用排他的投影 guard，
正文写入采用共享 guard。锁范围必须覆盖完整的资料依赖集合，而新步骤可能引入无法预先完整确定的资料空间。
因此不同任务的普通写入可并行，但一次资料清理可能暂时阻塞所有正文写入。
请求治理使用单独的全局短事务锁，保证多实例全局预算和成对租约不超卖。
永久清理会话时，同一事务删除该会话的限流事件和对应租约的两侧记录。客户端限流事件按自身窗口到期。

## 聊天回收与清理

会话软删除在同一事务取消尚未完成的关联任务。七天回收期限从首次有效删除时间起算。
回收目录按删除时间倒序分页，同一时刻按会话引用倒序排列。当前账号的游标记录仍在库中但已经到期时，续页为空。
恢复会话保留首问标题和原任务的执行截止时间，已取消的任务保持终态。
软删除即时记录外部删除事实；永久删除和到期清理先记录永久删除事实，再删除在线记录。
外部账本锁始终先于数据库事务锁；恢复成功提交后才撤销可恢复的外部事实。
提交结果未知时保留删除事实，旧快照继续受删除约束。

资料撤权在同一业务事务中记录撤权修订、清除派生正文并登记 `physical_erasure_obligations`。
在线零残留只证明逻辑擦除；关系重写、WAL 退休及独立物理证据由维护身份完成，运行仓储不得自行宣布物理完成。
清理事务按候选批次提交，取得身份锁后复查恢复及续期状态；任务保留候选使用微秒生成列与索引。
未采用的附件按本轮维护开始时点清理，恰好到期的草稿及其分块一并删除。已采用原件随会话保留。
任务恢复按排队与过期租约分别选取有界候选后合并，避免按全部任务主键逐行过滤。

容量门禁读取整库大小和受限主机维护身份采集的 PGDATA 卷容量；采样缺失或过期时拒绝新受理。
已受理结果与删除维护继续完成，仓储不请求 CHECKPOINT 或宣称旧页面已擦除。

## 验证入口

真实 PostgreSQL 候选由 `tests/postgres_test_support.py` 统一初始化，必须显式提供
`LYRAFLOCK_TEST_POSTGRES_BINDINGS`，不得自动连接默认实例。
核心并发、事务回滚、正文序号、时间精度和撤权验证位于
[tests/integration/tasks/test_postgres_core.py](../../../../tests/integration/tasks/test_postgres_core.py)。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- [\_\_init\_\_.py](__init__.py) — 组织 PostgreSQL 会话的读取、原子工作单元、幂等、事实、容量维护与行映射。
- [agreement\_index.py](agreement_index.py) — 在当前会话的消息序号索引上增量登记用户约定。词项索引只保存原消息定位。
- [attachments.py](attachments.py) — 私有附件按会话归属存储。原件分块随附件和会话级联清理，任务引用在受理事务内认领。
- [business\_audit.py](business_audit.py) — PostgreSQL 业务审计记录的单一编码、插入与严格解码边界。
- [conversation\_facts.py](conversation_facts.py) — 会话软删除与当前事实的受控写入职责。
- [deletion\_journal.py](deletion_journal.py) — 会话回收事务依赖的外部删除记录端口；具体账本与密钥由组合根注入。
- [descriptions.json](descriptions.json) — 维护所属数据库对象的中文语义与实现引用，供原生元数据发布、离线查询和参考文档共同消费。
- [idempotency.py](idempotency.py) — 以 owner、会话、操作和键引用联合限定消息幂等记录。
- [idempotency\_rows.py](idempotency_rows.py) — 把当前幂等 PostgreSQL 行解码为应用逻辑时间输入，不拥有事务或时间规则。
- [json\_codec.py](json_codec.py) — 会话 PostgreSQL 字段形状、格式异常和 UTC 时间的存储边界。
- [knowledge\_maintenance.py](knowledge_maintenance.py) — 同一在线写事务中的资料撤权边界、派生内容擦除和独立回读。
- [maintenance.py](maintenance.py) — PostgreSQL 容量门禁与生命周期清理；物理重写和 WAL 退休由独立维护身份完成。
- [maintenance\_sql.py](maintenance_sql.py) — 提供会话计数准入、幂等终态保留和请求治理临时状态清理的无提交纯 SQL 原语。
- [persistence.py](persistence.py) — 在调用方已打开的 PostgreSQL 事务内执行 owner 限定会话检查及消息和事实单表写入。
- [readers.py](readers.py) — 按可信 owner 限定读取会话、历史和消息，并在同一 owner 边界内解析分页游标。
- [recycle.py](recycle.py) — 当前会话库的回收目录、恢复和单条永久删除事务；到期清理复用相同清除原语。
- [request\_governance.py](request_governance.py) — PostgreSQL 消息准入、频率窗口和成对租约；一次短事务完成全局并发裁决。
- [row\_mapping.py](row_mapping.py) — PostgreSQL durable 行到应用 DTO 的严格映射。
- [runtime\_host.py](runtime_host.py) — 会话各职责模块共享的 PostgreSQL 数据库、治理策略与删除账本。
- [store.py](store.py) — 会话、消息、幂等、审计与任务共享的原生异步 PostgreSQL 仓储。
- [unit\_of\_work.py](unit_of_work.py) — 把容量与预算检查、owner 可见性、消息序号、事实和幂等终态提交封装为原子工作单元。
- [validation.py](validation.py) — 校验 PostgreSQL 候选中的会话持久记录，异常数据阻止发布。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
