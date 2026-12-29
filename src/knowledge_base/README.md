<a id="knowledge_base-活动实现包"></a>

# knowledge_base 知识库实现

这里是当前知识库技术规范在 Python 中的唯一实现包。使用哪一版规范由 `release/current.json` 指定。
规范正文位于 [`docs/knowledge_base/contract`](../../docs/knowledge_base/contract/README.md)。
应用通过 `KnowledgeQueryPort` 解析范围、检索与重新授权，通过 `KnowledgeAnalysisPort` 读取授权目录与原文，
通过 `KnowledgeActiveSourcesPort` 取得活动版本及来源目录快照。三个端口由组合根显式交付并复用既有资源；
活动来源快照不授予后续正文读取权限。应用用例层依赖中立合同，具体服务与适配器由组合根连接。

## 按维护问题定位

| 需要处理的事项                                 | 阅读路径                                                                                                                                    |
|------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------|
| 新资料为何不可检索、权利确认与构建启用有何区别 | [管理目录与宿主任务](#管理目录与宿主任务)，再对照[控制面合同](../../docs/knowledge_base/contract/specifications/control_plane.md)           |
| 目录、原文读取、知识检索与重授权如何协作       | [查询、评测与基础设施](#查询评测与基础设施)，再对照[查询与任务合同](../../docs/knowledge_base/contract/specifications/query_and_answers.md) |
| 任务如何执行、哪些状态能证明成功               | [运行信号与保证范围](#运行信号与保证范围)及[制品身份与维护](#制品身份与维护)                                                                |
| PostgreSQL 表、基线分片、数据库角色由谁管理    | [PostgreSQL 基线与准入](#postgresql-基线与准入)                                                                                             |
| 开发校准、版本评测与在线启用如何区分           | [检索校准与版本评测](#检索校准与版本评测)和[评测合同](../../docs/knowledge_base/contract/specifications/evaluation.md)                      |
| 备份、撤权及恢复哪些能力已真正开放             | [备份与恢复范围](#备份与恢复范围)，按[恢复规范](../../docs/knowledge_base/contract/specifications/recovery.md)区分实现与目标                |
| 修改后在哪里核验                               | [验证入口](#验证入口)                                                                                                                       |

本文件解释活动包的代码职责与执行边界；数据库约束、业务命令和恢复条件仍由上述合同完整定义，
现场可用性须由实际运行与准入证据确认。

文件处理与发布分别由 `domain/governance/processing.py`、`publication.py` 定义合同，
`ports/processing.py`、`publication.py` 定义读取、存储、权限复核和唤醒能力，`application/publication.py` 编排固定快照下的有界步骤。
PostgreSQL 适配器实现阶段持久化、空间唯一活动流程、修订和租约；阶段历史复用真实业务事务，已有 outbox 不复制。
工作台 HTTP 只认证、校验和投影，工作台组合根注册发布周期维护；知识核心不依赖工作台、HTTP 或页面。
状态机、停止边界、授权委托及数据库约束见[持久空间发布与处理历史](../../docs/knowledge_base/contract/specifications/control_plane.md#持久空间发布与处理历史)。

依赖方向固定为：`cli → workers → composition → adapters → application → ports → evaluation → domain`。其中：

- `domain` 保存纯值对象、状态规则和内部服务端点 profile，并按 `analysis`、`query`、`import_processing`、`build`、`governance`、`execution`、`evaluation` 与 `foundation` 分包；
- `ports` 声明应用流程依赖的能力，以及交给受信管理入口的控制、预览和评测端口聚合；
- `evaluation` 保存纯评测输入、冻结证据、计分与校准规则，查询观察值归 `domain`；
- `application` 编排资料导入、索引构建、知识查询、重授权和本机管理流程；
- `adapters` 按文档处理、构建、治理、执行和查询能力归组实现，并保留 `postgres`、`filesystem`、`evaluation`、`qdrant`、`tei` 存储或运行适配包；跨适配器构建装配集中在 `adapters/build_runtime.py`；
- `adapters/evaluation` 拥有评测容器、安装核验和控制通道，`application/evaluation` 负责数据集授权上下文；
- `composition` 和 `cli` 只负责唯一生产装配与类型化入口。

跨域评测业务循环归 `app.evaluation`；本包继续拥有知识领域评测规则、数据集授权和实际查询会话。
组合根创建具体仓储；工作台消费 `ports.management.KnowledgeManagementPortsV1`，不借用组合层类型。

## 管理目录与宿主任务

### 资料、权利与发布状态

导入包的 `accepted` 表示该包的处理结果已在目录事务提交，不单独证明来源权利已经确认，
也不表示资料已经进入当前可查询版本。待确认资料仍可保留 `accepted` 包，目录另外投影其权利状态；
只有权利、材料访问及构建条件满足后，才进入对应的构建和启用流程。
`pending_use` 按有效来源版本提供待处理目录，包含仍有效的补充版本。组织私有空间的规则可由发布准备默认采用，
资料例外在使用确认提交前设置。发布仓储负责草稿与确认快照的持久化，使用条件确认由控制事务
核验主体、规则修订和幂等；工作台负责表单编辑及原操作接续。
来源的 `readable/recycled/revoked` 描述访问与回收状态，知识版本的构建、封存及活动指针描述发布状态，
两者不能用一个“已完成”替代。回收恢复不等于永久撤权恢复；`revoked` 不可逆。
字段及事务规则由[控制面规范](../../docs/knowledge_base/contract/specifications/control_plane.md#postgresql-blueprint)维护，
权利确认和到期条件由[治理规范](../../docs/knowledge_base/contract/specifications/governance.md)维护。

### 目录投影与文档读取

管理目录共用 `domain/governance/management_catalog.py` 的不可变行及分页类型。
PostgreSQL adapter 按完整字段和原身份严格解码；应用端口返回具名结果，HTTP/OpenAPI 与前端类型直接投影。
空间列表的刷新状态保留显式 null，构建容量超限独立返回；构建内部变更游标不代替外层目录游标。

文档读取以只读 `query_document_directory_v1` 返回原文件名、来源版本及规范文档身份，再按材料策略
和当前许可筛选。名称匹配依次使用 NFC 及大小写归一后的完整名称、无扩展名名称和前缀；多匹配返回
已授权候选，不把输入的名称当路径或读取凭据。选定文件的来源版本必须与活动整空间成员一致，同来源
其他原文件不进入该次冻结范围。构建完成与单文档诊断构建都不替代整空间版本启用。
有限候选先按当前文件权限筛选，再在可读集合中选择最佳名称匹配层；拒权全名不遮蔽可读前缀。
候选超过上限时明确返回范围过宽，需要收窄选择，不能把截断结果解释为没有资料。

查询安装的可读性核验不是“路径存在”检查：安装器在查询探针、绑定记录目录及规范正文根上为当前选定的应用 UID 与固定评测 UID 配置并回读精确 POSIX ACL；探针、记录文件和父目录分别要求登记的读取或遍历权限，不通过扩大 group/other 权限补救。安装入口见 [`deploy/knowledge_base/install_query.py`](../../deploy/knowledge_base/install_query.py)，运行时再由 [`query_installation.py`](adapters/filesystem/query_installation.py) 与 [`query_verification.py`](adapters/filesystem/query_verification.py) 核对冻结身份。该安装可读性证明不代替每次实际资料读取的当前授权。

目录、检索和原文读取作为只读任务能力提供证据。目录定位可按名称前缀收窄；原文读取冻结规范材料节点，
按字符窗口继续，不受检索切片边界限制。每次读取重新核验当前授权。
目录中的名称与来源范围同时生效，不因指定来源而忽略名称。原文工具的 `names` 选择具体文件，
未指定名称时沿原来源读取全部文件；续页不能重新选择文件或版本。文件名的规范身份由中立合同维护，
知识领域负责匹配与解析，文件名不能替代原文件身份或授权。

模型轮次与独立子任务由 `agent_runtime` 推进；`app.application.tasks` 负责业务受理、授权、工具及持久化适配。
模型决定如何综合，本包不拥有模型裁决或用户任务状态。
同步检索使用当前活动知识版本。问题中的报告期、历史事实和未来计划属于查询内容，
不会因日期措辞触发拒绝，也不提供历史或未来知识版本选择；当前资料的时效与访问许可仍逐项核验。

解析器生成的 `parser_identity.coverage_contract=text_and_media/v2` 与原解析结果一起持久化。
文字与表格的结构缺失仍拒绝。文件库索引图片作者说明、原生图表系列，以及宿主实例模型识别的图片和扫描页内容。每段识别材料保留原件定位、方法和模型身份。未完整识别的媒体计入 `skipped`，由 `images_not_interpreted` 反映覆盖范围。聊天附件的逐页视觉问答使用会话授权。
图片发现同时核对原件结构：PDF 盘点原页与嵌套 Form 的图片对象，OOXML 盘点媒体成员及实际展示位置，
与布局发现数取较大值。图片识别与源结构盘点分别核对，失败及源对象超限不生成完整覆盖声明。
历史解析未保存该声明时保留原记录，不补造覆盖证明。

`apply_catalog_schema` 负责空库安装和精确当前目录核验。
完整角色、结构、函数、RLS 和授权摘要必须匹配当前预期目录；安装在同一事务锁内执行，
完成后重新核对当前目录。部分目录、额外对象或其他结构差异均拒绝，既有业务记录保留。
安装范围见[数据库基线与安装范围](../../docs/knowledge_base/contract/specifications/delivery_and_operations.md#数据库基线与安装范围)。

[linux_task_engine.py](adapters/execution/linux_task_engine.py) 是宿主任务的唯一生命周期协调者，负责启动恢复顺序、
原尝试身份、截止时间、锁及 FD 持有期，以及数据库采用后的清理授权与资源释放。
[task_profiles.py](adapters/execution/task_profiles.py) 解析冻结配置，消费已核验的镜像、driver 与隔离端点，
通过受限 reader 按调用读取当前应用身份及 SFTP 绑定；不持有引擎或重新选择部署根。
[task_records.py](adapters/execution/task_records.py) 维护持久 DTO 与规范编码；
记录与当前 profile、磁盘 owner 和 sidecar 的重绑仍由引擎负责。
[task_runtime_files.py](adapters/execution/task_runtime_files.py) 实现稳定读写、原子发布和双文件退休，
返回实际 owner 退休事实；[build_wake.py](adapters/build/build_wake.py) 维护耐久唤醒及 generation。
Linux 的生产与隔离分支在任务恢复记录和已授权操作目录退休时，均沿同一父目录 FD 删除、同步并复核绑定。
固定运行根缺失是完整性失败；恢复记录明确拥有的操作目录已不存在时，同步原父目录后可接续清理。
`runtime_layout` 统一声明固定运行目录；runtime preparation 在任务单元启动前建立
`qdrant-task`、`access-change-task` 等 root 私有目录，引擎只创建原 outbox 的操作子目录。
任务代码和原 outbox 身份确定请求路径，引擎再与冻结 mount 核对。启动 argv 只描述启动参数。
owner 删除事实在同步与后验之前记录，后续失败继续传播。Linux 唤醒读取、发布、替换、扫描与确认
始终使用同一已锁定目录 FD；目录换绑会失败，临时叶只在原目录中清理。
引擎在数据库采用后取得授权，核实原容器缺失并精确清理运行文件，再发布耐久唤醒、执行后续处理、退休恢复记录。
direct 输入目录删除后同步原父目录，再允许退休 owner；保留输入目录的回滚同步原目录中的叶删除。
整目录清理只同步一次，同步失败继续保留恢复记录。已清理的输入、请求、结果及临时凭据目录可按原记录接续；
已采用任务的产出凭据继续由原下游操作持有，不因宿主恢复而取得额外清理授权。
采用后清理的响应丢失重试，须在固定运行根内证明原记录及操作目录均已不存在，按父目录合并同步后再核对
原容器和标签空态；固定根丢失不能作为清理成功。
唤醒失败保留清理收据；旧 invocation 的 ACK 或 pending 反馈不能覆盖新 generation。

## 查询、评测与基础设施

查询资源运行值唯一来自 `agent_contracts.knowledge.query_request.KNOWLEDGE_QUERY_RESOURCE_POLICY_V1`：
每个 `QueryExecutionCoreV1` 最多 4 个准入调用、同一规范范围最多 2 个，独立等待位 16 个，等待最多
1000 ms。单次查询、重授权或 Gold 准备从进入核心起最多 10 秒。总时限包含排队并受调用方截止收紧。
预检、检索、关系与授权读取、打包各阶段上限依次为 500、8000、1000 和 500 ms。安全重试的新请求仍消耗原任务轮剩余预算。
空间解析、活动来源快照及目录/原文读取使用各自边界，不进入这套准入。生产组合根为每个 `RuntimeApplicationContainer` 装配
一个查询核心，发布候选与离线会话的核心独立计数；具体范围见[查询准入](../../docs/knowledge_base/contract/specifications/query_and_answers.md#38-并发队列与查询预算)。
DTO、准入和预算收紧引用同一策略；机器合同维护版本规范并检查等值，请求不解析候选锁。
规范评测的 concurrency=4 是独立约定，不能据此调整查询准入。

评测材料的目录分页、正文二次授权、原文位置核对、草稿选样和定义发布由 `application`
统一编排。工作台只提供当前账户快照和固定 CAS 分段读取，并将原操作及错误转成页面状态；
开发草稿和后台准备调用同一准备规则，不能在工作台复制选样逻辑。

PostgreSQL 驱动只能由 `knowledge_base.adapters.postgres.connection` 导入。Qdrant、TEI 和内部服务端点
同样由本包拥有；`safe_upstream` 只保留可跨业务复用的中立网络能力。

应用存储的运行身份与权限直接引用部署布局合同。父工作器的密封任务输入复用固定运行绑定读取器；
Qdrant 控制工作器与查询、构建共用稳定 Secret 读取器，宿主按各执行身份投影 0400 凭据。
文件读取通过不代表任务已获业务授权，后续仍须核对密封身份、当前基线及截止。

服务端点由 `domain/execution/service_endpoints.py` 的两套闭集 profile 拥有。HBA 的构建、评测、控制和删除维护
来源与运行属性共同读取对应地址计划；完整端点身份覆盖全部独立路由，初始化制品绑定该身份与 HBA 摘要。
父工作器的运行绑定仍只承载其执行所需字段；镜像与安装记录变化须重新生成并由原探针核验。
Qdrant 的连接地址与 HTTP Host authority 共用端点对象中的协议端口。

查询 Service 保持对唯一执行核心的薄封装；正文读取能力由应用层的一次性授权上下文持有，退出时失效。
ACL 的摘要、结构及 deny、范围、allow 和时效裁决均基于同一份私有规范快照，不重复读取可变原输入。
数值资格登记及嵌套表头、
单位定义在模块加载时冻结，XLSX 提取和查询直接读取同一登记；需要 JSON 数组的边界单独编码。
原生 XLSX 流式索引只排除无值、无公式、无扩展内容的样式空格；显式空共享字符串仍保留坐标。
Docling 未覆盖的原生格及没有物理格的合并起点按工作表、行列和原件跨度补成独立规范表格节点，
不推断表头或业务关系。
因此规范表格节点数可能多于 Docling 原始表对象数，补齐节点仍受现有材料及资源预算限制。
时效投影仅排序本次计算使用的序列，成功和拒绝均不改变调用方持有的来源及关系顺序。
`evaluation` 复用该核心并收集评测观察，校准和真值不会进入生产查询决策。导入取消先通知专属线程
停止后续文件工作，重复取消仍等待在途边界结束并关闭句柄；清理失败也须收回专属线程池。
数据库领取与最终采用仍由当前租约和原尝试身份约束。

OOXML 分类、预检和原格溯源共用 XML 字节读取规则，核对 UTF-8、UTF-16 声明与内容，并按解析事件
拒绝实际 DTD 和实体声明。累计字节、深度及语义容量独立受限，解析关闭产生的尾部事件也进入核验；
注释或 CDATA 中的声明样例按普通文字处理。
标准 XML 部件以外，仅接受已核实类型与引用的 XLSX 打印设置、普通批注的静态 VML，
以及类型与文件签名匹配的被动栅格图。VML 还须核对静态 Note 形状与批注单元格的一一对应关系。
未知二进制部件不因声明为普通文本而放行；工作表和打印设置使用 OOXML 关系定位，不依赖编号文件名。

Qdrant 查询与构建写入各自持有独立 HTTP 客户端。构建端口、JWT 交接与声明核对、集合授权、
稳定凭据读取、有界 JSON 及错误定义归属 `adapters/qdrant/protocol.py`。宿主交接和构建适配器直接
引用该协议模块；它不创建连接，并统一限定目标集合读写与复用基准只读的权限。
点身份摘要、float32 冻结和回读核验归属 `adapters/qdrant/point_protocol.py`，写入、增量读取及控制工作器
都遵循这套协议。宿主辅助程序的路径由 `agent_contracts/deployment/runtime_layout.py` 统一声明，安装器和
调用方都直接引用这份声明。TEI 单文本接口、响应和失败类型定义在
`ports/embedding.py`，查询与文档向量适配器只依赖该端口；具体 TEI 客户端由组合根装配。

## 运行信号与保证范围

每个信号只回答特定问题。本次操作若还需判断权限、写入或完成状态，可按下表找到对应的证据。

| 对象或信号              | 本步骤核实或交付                                   | 还需核实的事实                                                                 |
|-------------------------|----------------------------------------------------|--------------------------------------------------------------------------------|
| 领域值对象与领取快照    | 字段格式、摘要关系和构造时的状态组合               | 当前权限、租约有效性和外部资源是否仍存在，分别以执行时的权威状态为准。         |
| Qdrant JWT 交接         | 头部、声明、任务与截止绑定，清零移交的可变缓冲区   | 服务端验证签名和凭据条件。交接结果不证明本地验签、撤权查询或其他内存副本清除。 |
| Qdrant 与 TEI HTTP 响应 | 请求范围、响应状态、媒体类型、容量和可解码结构     | 业务适配器核对 Qdrant 点内容和写入结果，或核对 TEI 向量维数和归一化。          |
| 文件身份快照            | 读取前后的名字绑定、所有权、权限及登记的稳定元数据 | 排他锁、文件不可变性和正文签名各需独立证据。绝对路径本身不足以证明来源。       |
| 解析任务认证响应        | 把一次任务交换绑定到凭据和输入，交付解析候选       | 父进程须重建并核验候选文件，完成所需扫描和目录提交，才能确认业务准入。         |
| 共用父工作启动返回      | 按权威绑定启动资料导入或索引构建，交还控制权       | 资料处理、索引封存和整个操作的完成状态以数据库权威结果为准。                   |

正文 UTF-8 字节数和 JSON 编码后的 HTTP 请求字节数分别受限，不能把正文上限直接当成可发送请求大小。
调用方单调时钟截止、构建任务执行截止、凭据截止和客户端单次上限也分别承担不同责任；后续外部动作
必须沿用适用预算，不得因换批次或进入回读阶段而重置。

Docker CLI 的普通输出捕获与父生命周期受管调用共用有界事件循环：循环核对绝对截止，
逐块读取按累计输出容量受限；退出 pidfd 注销一次，管道按自身事件读到 EOF。普通调用保留输出换行，超时报告失败；
附着启动有界捕获 stdout 中的内部执行结果，stderr 保持原通道；应用层核验执行结果后，
在资源清理前逐字重发原公开 stdout。内部执行结果和公开输出共用执行器的容量上限。

构建任务与 outbox 完成动作的返回行解码和身份核对在同一写事务内执行，不把身份拒绝延迟到提交之后。
Qdrant、deletion、access-change 使用同一固定结果文件编码成功或失败执行陈述。失败仅登记任务、尝试、
执行阶段与闭集原因码，不证明副作用未发生；调度输出投影已验证的诊断，数据库仍只采用独立核验的业务结果。
结果先在同目录的匿名 inode 中完整写入并同步，再原子发布固定名称且拒绝覆盖；写入中断由内核释放
匿名文件，恢复不会读到半份 JSON，也不增加带名称的临时文件或清理分支。
结果缺失或执行失败后的正式对账可以通过任务专属观察证明目标完成，应用删除仍使用其专属终止与恢复合同。
知识域绑定原删除义务与终态结果，宿主适配器核对安装、存储和进程事实；应用在同一事务内清理派生内容并记录持久撤权，
SQL 独立核验原义务与完成证明后采用结果。
签发凭据执行 JWT 验证及消费者交接；撤销通过独立负向探测确认，无法证明的部分效果保持结果未知。
外部任务副作用和数据库提交仍是两个边界；结果未知时只能进入已经登记的回读或对账流程，不能把它们
称为分布式原子提交，也不能通过无条件重试假定外部操作未发生。

本地构建清理由 `run-due --task-set deletion` 消费数据库已经登记的固定义务。`domain/governance/deletion.py`
限定目标身份，`adapters/filesystem/deletion_target.py` 负责稳定 FD 与精确叶操作，宿主 engine 独立读取
父容器生命周期，`workers/deletion_once.py` 产生实际任务结果。文件目标在同一父 FD 上确认缺失、同步目录
元数据后再次确认缺失，同步或复核失败保持结果未知；无宿主路径的缓存仍以父容器生命周期为依据。
独立观察不改动目录项。本地清理与 Qdrant 控制共用
`one_shot_observation` 和现有结果核验流程；平台跳过的文件系统测试不代表 Linux 清理已经实测。

内部调度由同一个 `InternalScheduledInvocationV1` 对象贯穿应用与调度端口，只表达命令和适用任务集合。
当前执行 `run-due` 与 `access-change-publish-due`；访问发布任务的未知结果始终先对账。
运维 CLI 仍要求 `run-due` 携带 `--reconcile-result-unknown`，启动身份中的同名字段由命令派生。
访问变化由 `access-change-publish-due` 先对账未知结果，再扫描权利到期并消费已提交 outbox。
访问变化发布只允许回读原键来对账未知结果，不以重新发布掩盖结果不明。
当前没有首次基准发布入口；完整能力边界见[备份与恢复范围](#备份与恢复范围)。
导入与构建处理的跟随决策由应用层从类型化命令生成，宿主 CLI 消费执行计划。
后台任务跟随读取原操作的数据库 `task_types`，在精确清理与控制槽释放后唤醒对应固定服务。
Qdrant 控制动作由领域枚举统一
登记，构建请求、宿主驱动、生产者和独立观察者使用同一闭集。

三类 one-shot 在调度前检查原尝试残留，经控制角色的只读、可重复读事务确认 PostgreSQL 已采用的
终态后，才重发原身份清理。宿主在删除输入前原子保存 root 独占的清理记录，包含原任务、生产者
上下文、所有权和完整容器 ID；部分清理或响应丢失后沿该记录继续，全部完成后删除记录。记录不含
Secret，也不自行证明业务完成；未采用、尝试变化或数据库读取不确定时均不得开始清理。

一次尝试由宿主引擎负责到底。引擎先核对原尝试残留与数据库采用状态，再执行任务或观察未知结果。持久采用后清理，最后释放资源或唤醒后续任务。等待唤醒期间仍由原尝试持有持久记录和 FD。
producer 任务及结果变体由 `domain/execution/task_result.py` 描述，删除领取闭集由 `domain/governance/deletion_claim.py` 描述，
Qdrant 构建 setup 动作与计数由 `domain/governance/outbox.py` 的 create/issue 集合派生，撤销不属于 setup。

Qdrant 集合创建、控制任务读回和构建写入共用 `adapters/qdrant/collection_schema.py` 的模式与解析规则。
集合响应须明确成功，整数配置不得用浮点数或布尔数替代，量化配置必须明确返回；字段缺失不等于禁用。
解析保留真实配置，控制任务对类型合法但值不符的配置报告后置条件不匹配，构建写入在写入前拒绝。
运行计数和优化器状态不进入模式摘要；通过核对的既有模式摘要保持不变。

## PostgreSQL 基线与准入

PostgreSQL 建库基线由 `adapters/postgres/baseline/manifest.json` 登记的有序 SQL 分片组成。
manifest 统一定义分片顺序、角色、环境目录信息和能力授权闭集；资源加载器校验目录闭集并逐字节拼接，
不建立数据库连接。基线安装入口管理事务、锁及目录身份校验；wheel、镜像和 launcher 的打包入口消费同一组资源。
逻辑制品名、联合 SHA-256 和数据库最终目录身份共同确定完整基线。空业务目录一次安装，精确匹配的目录返回
无变更，其他差异拒绝。全过程沿用同一事务、锁及最小权限，安装后再次核对完整目录。

数据库名与 PostgreSQL 主版本要求来自 `POSTGRES_CONNECTION_POLICY_V1`，部署镜像身份由安装器核验，
知识库合同版本来自 release identity。分片边界位于顶层 DDL 对象之间，每个 PL/pgSQL 函数保持完整。
函数的完整预期身份从同一份 SQL 派生，表、视图与 RLS 使用已核对的结构摘要；两者与角色、schema、授权
共同构成目录结构快照。外层 SQL 注释不改变结构比较结果，但会更新迁移制品及其与目录快照的联合身份；
函数正文修订还会改变对应函数的结构身份。

CAS 在最终父目录的匿名 inode 中完整写入、同步并独立回读，然后建立不可覆盖的摘要名称。
发布前中断由内核释放匿名字节；发布后中断保留 PG 已登记的最终名称，由原发布组生命周期裁决采用与回收。
不支持匿名写入或安全链接发布的文件系统拒绝写入，不退回带名称的临时文件，也不扫描历史孤立文件。

当前合同位于 [`docs/knowledge_base/contract`](../../docs/knowledge_base/contract/README.md)，它定义实施要求，
不证明目标能力已经实现或已在某个宿主部署。活动包中的任务登记、生产组合和运行证据共同决定可执行范围；
未登记的能力应继续在领取或启动前拒绝，不以合同中出现了任务名称作为启用依据。

## 检索校准与版本评测

开发校准由登记的绑定探针执行，输入仅指定已封存构建与已发布开发集；原操作确定责任账户。
采集与重放复用评测任务镜像和私有控制通道，各自读取任务专用的只读策略。评测领取前核对其
开发校准记录，条件不足时只保留评测任务；正式构建、版本启用及在线查询不消费该记录或评测结果。
版本评测要求数据集角色为 `version_evaluation`，开发轨迹采集要求 `internal_development`；两者不能互换。
小样本工程验收不能代替实际使用中的质量评估，也不构成正式访问门槛。

## 备份与恢复范围

来源备份清单的固定路径由 `domain/governance/backup_source_inventory.py` 解释：原文件与规范文档、材料、证据
CAS 位于内容根下的 `cas/<空间十六进制>/sha256/aa/bb/<完整摘要>`，已发布副本保留
`canonical/<空间>/<知识版本>/<采用尝试>/sha256/aa/bb/<完整摘要>` 的实际位置。
相同物理路径只在摘要和长度完全相等时合并；同摘要的不同发布副本仍须逐项读取。
捕获范围由活动空间、无待发布访问修订、来源可读性或尚未到期的回收状态，以及已接受导入包共同限定；
它不等同于 PostgreSQL 全实例历史引用的完整盘点。

来源清单与原导入包的匹配由领域模型核验，包文件 SHA 对完整字节求值，不使用排除自身字段的
业务摘要。数据库保留来源清单捕获及按已落库备份身份读取原包的接口；应用未开放备份创建命令，
也未装配备份文件封存或上传流程。这些模型和数据库接口不能证明内容文件已经完成备份。

访问变化是否强制异地同步以控制库的 `kb_control.backup_set` 记录为准。没有备份记录时，访问变化可在
控制数据库治理事务内提交；已有记录后，新变化进入 `kb-access-change-publish-once` outbox，由固定
Restic/SFTP 适配器发布或读取同一原记录，核对空间、修订、摘要和远端回读结果后才完成采用。
已有备份记录时，受保护删除也要求对应访问变化具备经验证的远端副本；发布、配置或回读失败
均不表示同步完成，也不解除删除保护。
数据库规则见 [`27_control_access_and_deletion.sql`](adapters/postgres/baseline/27_control_access_and_deletion.sql)，
远端 I/O 与原记录回读分别由 [`access_change_repository.py`](adapters/governance/access_change_repository.py)
和 [`access_change_publish_once.py`](workers/access_change_publish_once.py) 实现。

异地维护仅执行访问变化发布及原键回读。首次基准发布、连续修订追平、跨库一致恢复点、隔离恢复及
恢复前撤权重放均无执行入口，完整要求见[恢复规范](../../docs/knowledge_base/contract/specifications/recovery.md)。
异地发布不构成恢复后的防复活证明；局部快照与来源清单也不构成 PostgreSQL、Qdrant 和内容文件的一致恢复点。
数据库目录入口只安装空库或核对当前完整结构，不执行业务数据恢复。

## 制品身份与维护

[`_binding_probe_build_identity.py`](adapters/governance/_binding_probe_build_identity.py) 中的开发源码空身份由受控交付构建
分别写入宿主 helper 提交、项目镜像提交及 launcher 摘要；镜像提交来自独立核验的 manifest，
公开组合安装要求宿主 wheel 与项目镜像来自同一选定提交。
不得把空身份改为可通过的默认值。固定 UID、端点 profile、任务集合和目录白名单属于已声明的
信任边界，修改它们时必须同时核对合同与消费者，不能仅为了消除字面量而改成任意配置。

如果行为发生变化，请一并更新受影响的说明和相应测试。README 中的自动生成部分取自各文件的职责说明，无需另写一份
文件清单。修改模块摘要后，运行 `scripts.docs.sync_repository_responsibilities` 重新生成目录，并检查生成结果是否一致。

准入结果须对应同一提交及仓库锁定工具链，并说明实际验证范围。局部通过与平台跳过不能作为整仓通过结论。
仓库准出、Windows 生命周期、角色镜像验收和真实知识库服务验证分别提供各自范围的证据。
目标部署须取得 PostgreSQL、Qdrant、TEI、解析任务、清理恢复及宿主权限证据；业务发布还须完成
对应集成验收，不能仅凭源码或镜像自检直接启用。

## 验证入口

知识服务镜像按锁定依赖和制品身份离线构建。工作台的应用服务使用同一发行的 wheel 与前端制品。
验收还要核实数据库、索引、只读知识材料、运行锁和各角色端口的配对，参见[工作台安装指南](../../deploy/workbench_host/README.md)。

以下命令用于具备仓库锁定开发工具链的验证环境，从仓库根目录执行；它们不是生产宿主启动命令。
局部验证用于定位问题：

```powershell
uv run lint-imports
uv run mypy src/knowledge_base
uv run python -B -m pytest -q tests/unit/knowledge_base
```

模块摘要或目录职责变更后同步导航；同步器包含写后核验。仓库完整准出使用验证脚本：

```powershell
uv run python -B -m scripts.docs.sync_repository_responsibilities --write
./scripts/validate_local.ps1
```

完整准出会在仓库外创建本次证据目录，并以退出码报告结果；默认仓库准出不能替代真实知识库服务验证。

PostgreSQL 的游标与事务接口由 `adapters/postgres/protocol.py` 提供，不导入连接驱动。只读目录、构建收尾和删除维护分别登记实际连接操作；Restic 的固定命令与有界执行位于同一仓库操作入口。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[adapters/](adapters)**
  - **[build/](adapters/build)**
    - [\_\_init\_\_.py](adapters/build/__init__.py) — 知识索引构建与发布适配器。
    - [build\_broker\_client.py](adapters/build/build_broker_client.py) — 在 kbctl 容器内经唯一 one-shot broker 启动资料处理/索引构建父工作。
    - [build\_wake.py](adapters/build/build_wake.py) — 持久构建唤醒记录与事件代次；不读取或裁决知识业务状态。
    - [qdrant\_build\_writer.py](adapters/build/qdrant_build_writer.py) — 按冻结字段核对 Qdrant 集合，并安全写入一次构建任务的证据点。
    - [vector\_reuse\_reader.py](adapters/build/vector_reuse_reader.py) — 在当前构建授权下核对封存点摘要，向共享构建器返回可复用稠密向量或重算原因。
  - **[document\_processing/](adapters/document_processing)**
    - [\_\_init\_\_.py](adapters/document_processing/__init__.py) — 资料导入、解析与内容安全适配器。
    - [\_clamav\_signature\_source.py](adapters/document_processing/_clamav_signature_source.py) — 稳定观察宿主固定 ClamAV 特征库，不承载 broker 业务流程。
    - [docling\_candidate.py](adapters/document_processing/docling_candidate.py) — 验证一次性文档解析任务输出，并形成可原子提交的规范资料结果。
    - [document\_parser.py](adapters/document_processing/document_parser.py) — 验证一次性文档解析任务的中立结果，并向应用暴露稳定候选。
    - [document\_processing\_runtime.py](adapters/document_processing/document_processing_runtime.py) — 稳定读取资料处理父工作器的固定运行制品身份。
    - [import\_claim\_resources.py](adapters/document_processing/import_claim_resources.py) — 组合资料领取专属的宿主扫描、Docling 验证与内容存储适配器。
    - [private\_document.py](adapters/document_processing/private_document.py) — 通过仅有输入和输出管道的短命进程读取私有文件。排队与解析共用期限，退出前回收所属进程与管道。
  - **[evaluation/](adapters/evaluation)**
    - [\_\_init\_\_.py](adapters/evaluation/__init__.py) — 评测宿主的配置核验、受控容器与控制通道适配器；不拥有纯计分算法。
    - [calibration\_host.py](adapters/evaluation/calibration_host.py) — 受控校准宿主复用评测容器、私有控制通道与实际进程核验；成功退出并清理后才返回发布输入。
    - [control\_channel.py](adapters/evaluation/control_channel.py) — 一次评测的本机控制通道：读取当前身份、保存单项观察；不给模型进程控制库凭据。
    - [execution\_configuration.py](adapters/evaluation/execution_configuration.py) — 从同一候选与安装目录能力解析评测网络和只读挂载，供启动规格及实际容器核对共用。
    - [execution\_host.py](adapters/evaluation/execution_host.py) — 评测宿主在 created 和实际 stdin 等待进程间核验同一 OCI、容器与固定安装输入。
    - [execution\_identity.py](adapters/evaluation/execution_identity.py) — 从唯一匿名标准输入绑定评测进程；安装事实不恢复宿主目录或 Docker 能力。
    - [host\_control.py](adapters/evaluation/host_control.py) — 原一次性宿主通过私有管道调用已安装的评测控制适配器，避免向宿主 zipapp 引入应用依赖。
    - [host\_execution.py](adapters/evaluation/host_execution.py) — 监督原评测容器的 stdin、控制通道与退出；复用原任务身份和截止，不领取或重试后台任务。
    - [postgres\_lifecycle.py](adapters/evaluation/postgres_lifecycle.py) — 宿主独占评测暂存库；固定 root helper 完成清理，工作器不能选择维护配置。
    - [resources.py](adapters/evaluation/resources.py) — 从本次 Linux 评测进程读取真实 CPU、RSS 和检索在途峰值；外部模型服务资源不混入。
  - **[execution/](adapters/execution)**
    - [\_\_init\_\_.py](adapters/execution/__init__.py) — 宿主容器、任务生命周期与运行时适配器。
    - [\_clamav\_peer.py](adapters/execution/_clamav_peer.py) — 经宿主已核验的目录探测本机 ClamAV，只返回应答进程的内核身份。
    - [\_docker\_attach.py](adapters/execution/_docker_attach.py) — 启动唯一 Docker attach 管道并返回异步进程；评测业务层不直接持有 subprocess 能力。
    - [\_posix\_scm\_rights.py](adapters/execution/_posix_scm_rights.py) — 集中实现 POSIX Unix socket 的 SCM\_RIGHTS 接收与描述符回收原语。
    - [\_posix\_unix\_stream.py](adapters/execution/_posix_unix_stream.py) — 集中持有评测本机 AF\_UNIX 流的创建与 peer credential 原语；不承载业务帧或授权语义。
    - [container\_policy.py](adapters/execution/container_policy.py) — 集中持有知识容器的独占标签命名空间与镜像继承例外。
    - [content\_task\_broker.py](adapters/execution/content_task_broker.py) — 父资料处理容器通过固定 Unix socket 调用宿主内容子任务 broker。
    - [content\_task\_broker\_host.py](adapters/execution/content_task_broker_host.py) — 在宿主上执行冻结 Docling 与 ClamAV 子任务的唯一生产适配器。
    - [content\_task\_broker\_process.py](adapters/execution/content_task_broker_process.py) — 启动并监督一次宿主内容任务 broker 的固定 POSIX 子进程。
    - [deployment\_paths.py](adapters/execution/deployment_paths.py) — 把部署方预先批准的隔离根绑定到既有宿主路径；不改变容器目标或业务权限。
    - [knowledge\_service\_endpoints\_runtime.py](adapters/execution/knowledge_service_endpoints_runtime.py) — 密封并重读本次 kbctl 或资料导入/构建父任务使用的内部服务端点。
    - [launcher\_host\_observation.py](adapters/execution/launcher_host_observation.py) — launcher 宿主权限观察和固定安装探针；日常不执行负向探针，证明由 binding provider 发布。
    - [launcher\_termination.py](adapters/execution/launcher_termination.py) — 本次 root 启动器的信号所有权与有限延期，不改变子进程信号 mask。
    - [linux\_launcher.py](adapters/execution/linux_launcher.py) — 实现 root 本机启动器的稳定文件、验证记录和 Docker 一次性运行边界。
    - [linux\_launcher\_proofs.py](adapters/execution/linux_launcher_proofs.py) — 选择 root launcher 的绑定工厂，通过固定独立 probe 复核安装证据与当前调用事实。
    - [linux\_task\_engine.py](adapters/execution/linux_task_engine.py) — 实现 root broker 独占的 Docker 生命周期、恢复记录和精确清理边界。
    - [one\_shot\_docker\_drivers.py](adapters/execution/one_shot_docker_drivers.py) — 登记一次性知识任务与固定容器入口之间的唯一映射。
    - [one\_shot\_observation.py](adapters/execution/one_shot_observation.py) — 通过同一宿主 broker 的独立 sealed-FD 读回已登记任务的后置条件。
    - [one\_shot\_runtime.py](adapters/execution/one_shot_runtime.py) — 实现 kbctl 容器侧的一次性任务 broker 客户端运行时。
    - [operation\_authority\_relay.py](adapters/execution/operation_authority_relay.py) — 空网络 broker 通过专用 Unix FD 请求宿主当前权限裁决，不取得数据库连接或凭据。
    - [root\_tmpfs.py](adapters/execution/root_tmpfs.py) — 核对 root 私有临时目录的身份及实际挂载选项。
    - [runtime\_log\_forwarder.py](adapters/execution/runtime_log_forwarder.py) — 宿主监督期间流式转发精确任务容器的安全事件；沿用容器缓冲，不建立第二份日志库。
    - [storage\_capacity.py](adapters/execution/storage_capacity.py) — 按知识实例登记的资源观测数据卷和同机共享设备的余量。
    - [task\_profiles.py](adapters/execution/task_profiles.py) — 冻结任务 profile 的解析与核验；只消费已核验端点及受限当前身份读取器。
    - [task\_records.py](adapters/execution/task_records.py) — 任务持久记录 DTO 与规范 codec；不持有 FD、恢复锁或清理授权裁决。
    - [task\_result\_consumer.py](adapters/execution/task_result_consumer.py) — 把 broker 只读结果 FD 交给唯一任务核验器，并绑定任务 profile 登记的 readback adapter。
    - [task\_runtime\_files.py](adapters/execution/task_runtime_files.py) — 任务恢复文件的稳定读写、原子发布和退休机制；资源生命周期由引擎裁决。
    - [visual\_relay.py](adapters/execution/visual_relay.py) — 在已认证的解析连接上逐幅移交密封像素，保持原解析任务的身份、顺序及截止时间。
  - **[filesystem/](adapters/filesystem)**
    - [\_\_init\_\_.py](adapters/filesystem/__init__.py) — 知识库受控文件读取、内容寻址写入与原子发布适配器。
    - [backend\_binding\_files.py](adapters/filesystem/backend_binding_files.py) — 后端固定 root 记录的稳定只读 ACL 文件、部署身份及不变输入检测；不执行 probe。
    - [build\_content.py](adapters/filesystem/build_content.py) — 索引构建按目录身份读取正文，并流式持久化独立证据正文。
    - [canonical\_evidence.py](adapters/filesystem/canonical_evidence.py) — 受信宿主封存构建暂存树，控制消费者独立验证版本只读正文。
    - [content\_addressed\_store.py](adapters/filesystem/content_addressed_store.py) — 在空间专属 POSIX 根内流式写入并原子发布不可变内容对象。
    - [deletion\_target.py](adapters/filesystem/deletion_target.py) — 以实际数据文件系统的稳定目录句柄绑定、删除并独立回读一个固定清理目标。
    - [evaluation\_verification.py](adapters/filesystem/evaluation_verification.py) — 开发评测核对安装制品、目标绑定、固定策略和校准记录。
    - [import\_inbox.py](adapters/filesystem/import_inbox.py) — 以 POSIX 目录句柄安全发现并流式读取不可变资料导入包。
    - [materials.py](adapters/filesystem/materials.py) — 从同一稳定句柄核验并读取已授权空间的原文件、材料和切片。
    - [query\_content.py](adapters/filesystem/query_content.py) — 知识查询与冻结资料分析共用的规范正文读取适配器；只读授权版本树，不读取 CAS 或调用方路径。
    - [query\_installation.py](adapters/filesystem/query_installation.py) — 核验知识库安装身份、查询挂载来源、读取 ACL 和当前数据库访问策略，形成可冻结的宿主事实。
    - [query\_verification.py](adapters/filesystem/query_verification.py) — 后端只读核验真实已登记的查询启用证据，不执行宿主 probe 或接受调用方通过结论。
    - [version\_baseline.py](adapters/filesystem/version_baseline.py) — 按发布身份选定版本，并从两份 root 管理文件验证知识合同基线。
    - [worker\_runtime\_binding\_file.py](adapters/filesystem/worker_runtime_binding_file.py) — 稳定读取一次性受控工作容器的 root 预置运行绑定文件。
  - **[governance/](adapters/governance)**
    - [\_\_init\_\_.py](adapters/governance/__init__.py) — 应用维护、绑定核验与访问治理适配器。
    - [\_binding\_probe\_build\_identity.py](adapters/governance/_binding_probe_build_identity.py) — 源码中的空构建身份。制品构建写入提交和 launcher 摘要。
    - [access\_change\_repository.py](adapters/governance/access_change_repository.py) — 通过固定 Restic/SFTP 工具发布或独立读取一条访问变化，不连接业务数据库。
    - [application\_binding.py](adapters/governance/application_binding.py) — 沿批准运行根的稳定描述符读取应用安装、原代次状态及唯一运维锁。
    - [application\_interruption.py](adapters/governance/application_interruption.py) — 核验应用中断的宿主身份和已采用终态，业务义务与时间关联交由领域合同检查。
    - [application\_lifecycle.py](adapters/governance/application_lifecycle.py) — 只读核对本次安装的 backend/gateway 完整配置与实际运行身份。
    - [application\_log\_inventory.py](adapters/governance/application_log_inventory.py) — 宿主按原容器身份采集两路日志，内容由各应用读取方逐行独立核验。
    - [application\_maintenance\_context.py](adapters/governance/application_maintenance_context.py) — 把安装、实际服务身份和存储绑定密封进原任务上下文，并分别执行维护与独立宿主观察。
    - [application\_transition.py](adapters/governance/application_transition.py) — 在原任务目录锁内协调应用安装切换与清理，核对持久任务账本中的未完成维护。
    - [binding\_probe.py](adapters/governance/binding_probe.py) — 执行已实现的宿主 binding，并由同一 root owner 发布绑定验证记录。
    - [binding\_probe\_contract.py](adapters/governance/binding_probe_contract.py) — 绑定探测的宿主协议、实测结果与可撤回的发布身份。
    - [binding\_probe\_linux.py](adapters/governance/binding_probe_linux.py) — `kb-binding-probe` 的固定 Linux 取证、构建验证记录重验与原子发布。
    - [binding\_record\_verifier.py](adapters/governance/binding_record_verifier.py) — 重算并核验只读运行绑定记录；仅持有文件读取能力，不引入宿主任务或网络执行器。
    - [native\_application\_control.py](adapters/governance/native_application_control.py) — 调用安装声明绑定的宿主维护助手，并核验原生服务身份。
    - [operation\_authority.py](adapters/governance/operation_authority.py) — 宿主 broker 通过固定认证 helper 取得原操作主体的当前权限交集，隔离账号存储。
    - [sftp\_binding.py](adapters/governance/sftp_binding.py) — 从固定 root 只读文件稳定读取 SFTP 部署身份；不读取业务参数或环境地址。
    - [visual\_recognition.py](adapters/governance/visual_recognition.py) — 宿主按导入操作复用一个实例绑定 helper。逐幅传递已核验像素，并在取消或截止时回收。
  - **[postgres/](adapters/postgres)**
    - **[baseline/](adapters/postgres/baseline)**
      - [00\_session\_and\_schemas.sql](adapters/postgres/baseline/00_session_and_schemas.sql) — 知识库当前唯一建库基线；空库按此安装，现有目录必须匹配当前完整身份。固定角色与数据库由 kb-postgres-init-once 创建；最终目录由读取器独立验证。
      - [10\_catalog\_import\_entry.sql](adapters/postgres/baseline/10_catalog_import_entry.sql) — Name: import\_package; Type: TABLE; Schema: kb\_catalog; Owner: kb\_catalog\_owner
      - [11\_catalog\_import\_completion.sql](adapters/postgres/baseline/11_catalog_import_completion.sql) — Name: finish\_import\_package\_processing(jsonb); Type: FUNCTION; Schema: kb\_catalog; Owner: kb\_catalog\_owner
      - [12\_catalog\_deletion\_and\_reads.sql](adapters/postgres/baseline/12_catalog_deletion_and_reads.sql) — 知识目录的删除、受控读取与来源状态核验，按空间、版本和内容引用限定作用范围。
      - [13\_catalog\_currentness\_projection.sql](adapters/postgres/baseline/13_catalog_currentness_projection.sql) — 真实读取与发布计划共用来源图解析；计划确认只投影现态，不写入权利或目录。
      - [20\_control\_import\_entry.sql](adapters/postgres/baseline/20_control_import_entry.sql) — 推进导入包的处理状态，并检查空间内尚未完成的应用删除。
      - [21\_control\_administrative\_commands.sql](adapters/postgres/baseline/21_control_administrative_commands.sql) — 知识库管理命令的受理与事务处理，以及来源恢复资格、构建治理快照的核验。
      - [22\_control\_claims.sql](adapters/postgres/baseline/22_control_claims.sql) — Name: canonical\_access\_change\_record\_v1(jsonb); Type: FUNCTION; Schema: kb\_control; Owner: kb\_control\_owner
      - [23\_control\_outbox\_claim.sql](adapters/postgres/baseline/23_control_outbox_claim.sql) — Name: outbox; Type: TABLE; Schema: kb\_control; Owner: kb\_control\_owner
      - [24\_control\_import\_commit.sql](adapters/postgres/baseline/24_control_import_commit.sql) — 导入与显式分享共用唯一 ACL 登记器；调用方已持有空间写锁。
      - [25\_control\_build\_completion.sql](adapters/postgres/baseline/25_control_build_completion.sql) — Name: build\_attempt; Type: TABLE; Schema: kb\_control; Owner: kb\_control\_owner
      - [26\_control\_outbox\_completion.sql](adapters/postgres/baseline/26_control_outbox_completion.sql) — Name: complete\_outbox\_task\_v1(uuid, text, bytea, jsonb, bytea, timestamp with time zone); Type: FUNCTION; Schema: kb\_control; Owner: kb\_control\_owner
      - [27\_control\_access\_and\_deletion.sql](adapters/postgres/baseline/27_control_access_and_deletion.sql) — 访问变化的唯一生效事务；仅控制所有者可调用，外部回读校验由发布完成入口负责。
      - [28\_control\_reads\_and\_scope.sql](adapters/postgres/baseline/28_control_reads_and_scope.sql) — Name: read\_access\_state\_v1(); Type: FUNCTION; Schema: kb\_control; Owner: kb\_control\_owner
      - [30\_relations\_and\_views.sql](adapters/postgres/baseline/30_relations_and_views.sql) — Name: canonical\_document; Type: TABLE; Schema: kb\_catalog; Owner: kb\_catalog\_owner
      - [31\_control\_cas\_publication.sql](adapters/postgres/baseline/31_control_cas_publication.sql) — CAS 发布登记、原事务采用与有限回收；不是历史目录扫描或通用 GC。
      - [40\_constraints\_indexes\_triggers.sql](adapters/postgres/baseline/40_constraints_indexes_triggers.sql) — Name: canonical\_document canonical\_document\_pkey; Type: CONSTRAINT; Schema: kb\_catalog; Owner: kb\_catalog\_owner
      - [50\_foreign\_keys.sql](adapters/postgres/baseline/50_foreign_keys.sql) — Name: canonical\_document canonical\_document\_space\_ref\_document\_parse\_result\_ref\_fkey; Type: FK CONSTRAINT; Schema: kb\_catalog; Owner: kb\_catalog\_owner
      - [60\_row\_security.sql](adapters/postgres/baseline/60_row_security.sql) — Name: canonical\_document; Type: ROW SECURITY; Schema: kb\_catalog; Owner: kb\_catalog\_owner
      - [70\_schema\_and\_function\_privileges.sql](adapters/postgres/baseline/70_schema_and_function_privileges.sql) — Name: SCHEMA kb\_catalog; Type: ACL; Schema: -; Owner: kb\_catalog\_owner
      - [71\_authorization\_privileges.sql](adapters/postgres/baseline/71_authorization_privileges.sql) — Name: TABLE canonical\_document; Type: ACL; Schema: kb\_catalog; Owner: kb\_catalog\_owner
      - [72\_management\_catalog.sql](adapters/postgres/baseline/72_management_catalog.sql) — 认证入口产生主体，知识核心决定组织、归属、ACL 和管理职责；NULL 只用于受信宿主维护。
      - [73\_evaluation\_storage.sql](adapters/postgres/baseline/73_evaluation_storage.sql) — 评测结构化记录与目录共用数据库事务；原文件和解析正文继续使用既有文件存储。
      - [74\_evaluation\_preparation.sql](adapters/postgres/baseline/74_evaluation_preparation.sql) — 评测拟稿只复用操作状态；固定准备描述与分批持久定义的身份在同一事务绑定。
      - [75\_processing\_history.sql](adapters/postgres/baseline/75_processing_history.sql) — 阶段在真实业务状态变更的同一事务写入；outbox 继续使用其原记录。
      - [76\_space\_publication.sql](adapters/postgres/baseline/76_space_publication.sql) — 空间发布策略、操作者草稿和固定确认快照。
      - [77\_publication\_advancement.sql](adapters/postgres/baseline/77_publication_advancement.sql) — 接续只消费已确认父发布；领取、停止与子操作受理在数据库内串行化。
      - [78\_rule\_publication.sql](adapters/postgres/baseline/78_rule_publication.sql) — 仅对工作台原始上传签发一次空间规则发布。自动流程没有账户身份，不能直接提交管理命令。
      - [manifest.json](adapters/postgres/baseline/manifest.json) — 声明 PostgreSQL 建库分片顺序、目录身份和能力授权闭集，供基线安装与目录一致性校验使用。
    - [\_\_init\_\_.py](adapters/postgres/__init__.py) — 知识库 PostgreSQL 适配器包；具体能力必须从其职责模块显式导入。
    - [analysis.py](adapters/postgres/analysis.py) — 全文目录按固定 query-reader 入口读取；采用保护使用独立短 PG 空间共享锁。
    - [baseline\_functions.py](adapters/postgres/baseline_functions.py) — 从唯一建库 SQL 与实际 `pg_proc` 属性形成相同的函数身份。
    - [baseline\_resources.py](adapters/postgres/baseline_resources.py) — 读取 PostgreSQL 建库基线目录 manifest，并以唯一顺序装配不可变 DDL 字节。
    - [build\_attempts.py](adapters/postgres/build_attempts.py) — 通过 PostgreSQL 受控函数领取、续持并提交索引构建任务。
    - [build\_finalization.py](adapters/postgres/build_finalization.py) — 控制角色经固定函数读取构建收尾快照，禁止直接读取 owner 表。
    - [build\_input.py](adapters/postgres/build_input.py) — 经构建任务的固定读取动作分页取得当前索引输入。
    - [cas\_publication.py](adapters/postgres/cas_publication.py) — 在独立短事务内耐久登记新 CAS 发布组，未知回执不授权物理写入。
    - [catalog\_identity.py](adapters/postgres/catalog_identity.py) — 保存 PostgreSQL 18 表、视图与 RLS 的已核对结构摘要；函数身份由唯一 DDL 派生。
    - [connection.py](adapters/postgres/connection.py) — 从固定文件 Secret 建立受控 PostgreSQL 连接，普通消费者始终使用显式事务。
    - [contract.py](adapters/postgres/contract.py) — 声明 PostgreSQL 固定连接身份、凭据角色与脱敏异常；不持有驱动、Socket 或 Secret 文件能力。
    - [control.py](adapters/postgres/control.py) — 经受控 PostgreSQL 函数实现知识库控制仓储端口。
    - [credentials.py](adapters/postgres/credentials.py) — 读取 PostgreSQL 固定文件 Secret 并形成宿主连接身份；不建立网络连接或解析 DNS。
    - [database\_migration.py](adapters/postgres/database_migration.py) — 使用 migrator 身份安装或核对当前知识库目录及说明。
    - [deletion.py](adapters/postgres/deletion.py) — 固定 PostgreSQL 删除任务的物理维护与独立只读回查，不接收自由表名或文件路径。
    - [description\_catalog.sql](adapters/postgres/description_catalog.sql) — 批量读取项目对象的准确身份、原生注释和 COMMENT 地址；不读取业务行或秘密。
    - [descriptions.json](adapters/postgres/descriptions.json) — 维护所属数据库对象的中文语义与实现引用，供原生元数据发布、离线查询和参考文档共同消费。
    - [descriptions.py](adapters/postgres/descriptions.py) — 在既有迁移连接和事务锁内发布 PostgreSQL 原生说明，独立于结构身份。
    - [errors.py](adapters/postgres/errors.py) — 在具体 PG 适配器边界转换已知失败；不吞取消、程序错误或领域裁决。
    - [evaluation\_analysis.py](adapters/postgres/evaluation_analysis.py) — 固定候选的资料目录与原文采用保护；共用资料服务，不解析活动或最新来源版本。
    - [evaluation\_preparation.py](adapters/postgres/evaluation_preparation.py) — 评测准备复用原操作表；独占连接只持会话锁，读文件时没有长事务或空间行锁。
    - [evaluation\_query.py](adapters/postgres/evaluation_query.py) — 固定已封存版本的离线只读端口；生产目录入口仍只解析活动版本。
    - [evaluation\_runs.py](adapters/postgres/evaluation_runs.py) — 评测运行、逐项观察和内容评阅的持久适配；正文始终随当前账户和来源授权读取。
    - [evaluation\_storage.py](adapters/postgres/evaluation_storage.py) — 评测结构化对象与来源关联在同一知识控制库保存，按引用授权读取。
    - [import\_catalog.py](adapters/postgres/import_catalog.py) — 只经资料导入受控函数推进 PostgreSQL 目录状态。
    - [import\_claim\_window.py](adapters/postgres/import_claim_window.py) — 由 PostgreSQL 18 生成资料包独占处理记录的引用与截止时间。
    - [init\_profile.py](adapters/postgres/init_profile.py) — 从固定内部端点 profile 生成 PostgreSQL HBA 与初始化身份制品。
    - [malware\_scan\_time.py](adapters/postgres/malware_scan_time.py) — 从固定 PostgreSQL 会话形成一次恶意内容扫描时间观察。
    - [management\_catalog.py](adapters/postgres/management_catalog.py) — 按领域目录类型严格解码 PostgreSQL 投影，缺项和类型错误属于完整性失败。
    - [migrations.py](adapters/postgres/migrations.py) — 以 `pg_catalog` 查询结果驱动知识库唯一建库基线。
    - [operation\_authority.py](adapters/postgres/operation_authority.py) — 由原数据库连接核对操作权限；离线认证端口只提供原主体的当前权限交集。
    - [outbox.py](adapters/postgres/outbox.py) — 一次性任务只经 PostgreSQL 受控函数领取、扫描和完成。
    - [preview.py](adapters/postgres/preview.py) — 预览只读取现有空间与目录安全视图；与业务控制写入使用不同数据库角色。
    - [processing.py](adapters/postgres/processing.py) — 通过固定只读函数聚合文件处理事实，不在适配器维护第二套任务状态。
    - [protocol.py](adapters/postgres/protocol.py) — PostgreSQL 适配器共用的无连接游标与事务协议，不持有 psycopg 或凭据能力。
    - [publication.py](adapters/postgres/publication.py) — 持久发布适配器；所有业务写入经固定函数，子命令复用控制事务实现。
    - [query.py](adapters/postgres/query.py) — 查询角色只消费既有安全视图和固定治理函数；连接不持有 owner 表权限。
    - [query\_session.py](adapters/postgres/query_session.py) — PG query-reader 固定读取核心；每条语句消费原截止，页超限明确拒绝。
    - [read\_scope.py](adapters/postgres/read_scope.py) — 单次来源重核独占连接；每次借用仍开启新事务，不保存授权结论或事务快照。
    - [visual\_backfill.py](adapters/postgres/visual_backfill.py) — 对已绑定空间分页读取需补建的当前头版本，每次在一个只读快照固定来源和修订。
  - **[qdrant/](adapters/qdrant)**
    - [\_\_init\_\_.py](adapters/qdrant/__init__.py) — Qdrant 的知识库专用协议适配器。
    - [client.py](adapters/qdrant/client.py) — Qdrant 构建写入的三项固定 HTTP 操作与请求、响应边界。
    - [collection\_schema.py](adapters/qdrant/collection_schema.py) — 在本地读取 Qdrant 集合的冻结字段并给出批准模式，供网络适配器与任务控制使用。
    - [control\_client.py](adapters/qdrant/control_client.py) — 在已绑定数据网络内执行有界 Qdrant 控制请求，供控制任务和显式元数据维护共用。
    - [descriptions.json](adapters/qdrant/descriptions.json) — 维护所属数据库对象的中文语义与实现引用，供原生元数据发布、离线查询和参考文档共同消费。
    - [descriptions.py](adapters/qdrant/descriptions.py) — 发布 Qdrant 集合级中文说明；说明不进入点 payload、向量模式或内容摘要。
    - [point\_protocol.py](adapters/qdrant/point_protocol.py) — Qdrant 点身份、float32 冻结和回读核验的纯协议；写入、复用与控制工作器共用。
    - [protocol.py](adapters/qdrant/protocol.py) — Qdrant 构建端口与读写共用的凭据、集合授权、有界 JSON 和错误协议；不建立网络连接。
    - [query.py](adapters/qdrant/query.py) — 固定只读 Qdrant 查询与嵌入服务查询嵌入；只返回不可变元数据负载，不返回正文。
  - **[query/](adapters/query)**
    - [\_\_init\_\_.py](adapters/query/__init__.py) — 检索、分词、嵌入与时区数据库适配器。
    - [document\_embedding.py](adapters/query/document_embedding.py) — 把固定嵌入服务单输入响应收窄为供应商中立文档向量。
    - [locked\_tokenizer.py](adapters/query/locked_tokenizer.py) — 从候选锁定文件加载分词器并返回可核对的令牌边界。
    - [locked\_tzdb.py](adapters/query/locked_tzdb.py) — 从已核候选绑定派生唯一受管时区 wheel 路径。
    - [tokenizer\_runtime\_binding.py](adapters/query/tokenizer_runtime_binding.py) — 密封并重读知识版本构建使用的候选分词器身份。
  - **[tei/](adapters/tei)**
    - [\_\_init\_\_.py](adapters/tei/__init__.py) — TEI 的知识库专用协议适配器。
    - [client.py](adapters/tei/client.py) — 锁定 TEI 文档向量接口的固定地址、单输入和有界响应边界。
  - [\_\_init\_\_.py](adapters/__init__.py) — 知识库外部资源适配器。
  - [build\_runtime.py](adapters/build_runtime.py) — 从固定挂载和固定内部客户端装配一次知识版本构建运行时。
  - [embedding-profile.json](adapters/embedding-profile.json) — 从当前知识库候选锁生成的嵌入配置，供建库、查询、评测和索引配对检查使用。
  - [embedding\_client.py](adapters/embedding_client.py) — 嵌入协议装配边界。业务调用只传入已选定的网络和版本。
  - [embedding\_instance.py](adapters/embedding_instance.py) — 在受信任的部署边界选取嵌入实例，保留发布候选的网络、隔离和分段策略。
  - [embedding\_profile.py](adapters/embedding_profile.py) — 从当前知识候选生成只读嵌入配置，建库、查询、评测和集合核验共用。
- **[application/](application)**
  - **[agent\_tools/](application/agent_tools)**
    - [\_\_init\_\_.py](application/agent_tools/__init__.py) — 知识域拥有的授权目录、检索、阅读和原来源事实投影。
    - [evidence.py](application/agent_tools/evidence.py) — 把已核授权的原检索证据投影为任务观察，供业务任务与评测共用。
    - [tools.py](application/agent_tools/tools.py) — 将授权资料目录、检索证据和原文分页读取转换成任务观察。
  - **[analysis/](application/analysis)**
    - [\_\_init\_\_.py](application/analysis/__init__.py) — 采用资料的全文读取、冻结授权及短事务采用保护。
    - [catalog\_facts.py](application/analysis/catalog_facts.py) — 把固定目录记录核为不可变资料事实；不读取正文或保存第二份目录。
    - [document\_reading.py](application/analysis/document_reading.py) — 原文阅读按规范材料组织范围与可读窗口；检索切片不决定原文覆盖。
    - [service.py](application/analysis/service.py) — 资料目录定位、完整原文窗口与来源授权；阅读不依赖检索切片，不管理任务或模型调用。
  - **[build/](application/build)**
    - [\_\_init\_\_.py](application/build/__init__.py) — 知识材料向量索引构建应用服务；能力从各自职责模块显式导入。
    - [coverage.py](application/build/coverage.py) — 控制面从封存材料原字节独立复算合格证据与不可检索结构的完整覆盖。
    - [evidence\_segmentation.py](application/build/evidence_segmentation.py) — 用锁定 tokenizer 核验检索证据的正文分段边界。
    - [evidence\_unit\_builder.py](application/build/evidence_unit_builder.py) — 把稳定规范正文转换为可复算身份的检索证据单元。
    - [finalization.py](application/build/finalization.py) — 在撤权和清理完成后独立重算清单，回读规范正文并提交版本采用。
    - [operation\_runner.py](application/build/operation_runner.py) — 按数据库业务身份启动一个知识版本的向量索引构建。
    - [vector\_index\_attempt.py](application/build/vector_index_attempt.py) — 把数据库固定的材料逐批构建为一次隔离向量索引尝试。
  - **[control/](application/control)**
    - [\_\_init\_\_.py](application/control/__init__.py) — 空间控制、操作幂等、数据库基线安装与固定内部任务编排。
    - [continuation.py](application/control/continuation.py) — 从权威知识操作状态决定观察对象与接续资格，不执行宿主动作。
    - [database\_migration.py](application/control/database_migration.py) — 通过独立内部入口安装或核对当前数据库目录，应用启动不得调用。
    - [evaluation.py](application/control/evaluation.py) — 从已保存的观察继续评阅；不重新生成答案，也不把缺少评阅当作质量结论。
    - [internal\_tasks.py](application/control/internal_tasks.py) — Qdrant 控制、已登记删除与访问变化发布任务的固定内部编排。
    - [kbctl\_runtime.py](application/control/kbctl_runtime.py) — 把 kbctl 固定逐字段参数解析并委托给类型化应用端口。
    - [local\_launcher.py](application/control/local_launcher.py) — 生成本机命令计划，并在 kbctl 容器内复核可信 launcher context。
    - [operations.py](application/control/operations.py) — 控制命令受理与只读状态应用服务。
    - [outbox\_scheduler.py](application/control/outbox_scheduler.py) — 按已登记任务类型执行待办、独立对账及终态清理。
    - [producer\_result\_verification.py](application/control/producer_result_verification.py) — 独立核验已登记的控制、删除、访问变化发布和评测退出结果。
  - **[evaluation/](application/evaluation)**
    - [\_\_init\_\_.py](application/evaluation/__init__.py) — 评测数据集的授权上下文与应用编排；不建立宿主资源。
    - [dataset\_context.py](application/evaluation/dataset_context.py) — 从解析目录与独立冻结的来源分组准备评测，不依赖候选构建、检索或模型。
  - **[import\_processing/](application/import_processing)**
    - [\_\_init\_\_.py](application/import_processing/__init__.py) — 从领取固定导入包到目录提交的应用服务。
    - [claim\_processor.py](application/import_processing/claim_processor.py) — 把已领取导入包按五个数据库阶段处理到一次原子目录提交。
    - [content\_safety.py](application/import_processing/content_safety.py) — 导入包正文在目录提交前执行的固定敏感内容检查。
    - [docx\_links.py](application/import_processing/docx_links.py) — 按 DOCX 部件、段落和表格位置读取显式超链接与静态字段。
    - [format\_classifier.py](application/import_processing/format_classifier.py) — 在稳定文件句柄上验证文件摘要、声明格式及原件结构。
    - [link\_targets.py](application/import_processing/link_targets.py) — 静态链接的准入规则；只检查目标字面量，永不访问目标。
    - [ooxml\_comments.py](application/import_processing/ooxml_comments.py) — 校验 XLSX 普通批注的静态 VML、工作表引用与批注单元格对应关系。
    - [ooxml\_package.py](application/import_processing/ooxml_package.py) — OOXML 部件身份、关系和工作簿布局的共用读取规则，不执行外部目标。
    - [operation\_runner.py](application/import_processing/operation_runner.py) — 按已提交操作引用领取并处理一个固定导入包。
    - [safe\_xml.py](application/import_processing/safe_xml.py) — 有界读取 OOXML 的 UTF-8 / UTF-16 字节；按解析事件拒绝 DTD 和实体声明。
    - [source\_document\_processing.py](application/import_processing/source_document_processing.py) — 按原始扫描、格式分类、无网络解析的固定顺序处理一个来源文件。
    - [source\_links.py](application/import_processing/source_links.py) — 静态链接记录和字面量读取；动态表达式只记录限制，不执行、不访问目标。
    - [visual\_backfill.py](application/import_processing/visual_backfill.py) — 从已受理的同一版本生成补建清单。原件、可见性和权利使用来源事实。
  - **[query/](application/query)**
    - [\_\_init\_\_.py](application/query/__init__.py) — 知识库唯一查询核心：计划、检索、全量授权、正文与证据装包。
    - [authorization.py](application/query/authorization.py) — 整批材料授权和一次性正文读取能力；不把目录对象或类型构造当成许可。
    - [core.py](application/query/core.py) — 执行授权检索、原文读取与来源核验，返回资料证据和查询状态。
    - [evaluation.py](application/query/evaluation.py) — 离线固定候选会话共享查询核心；不能注册为应用 KnowledgeQueryPort。
    - [facts.py](application/query/facts.py) — 从授权检索证据提取数值和原字节位置；需要回读上下文的表格片段不生成候选。
    - [gold.py](application/query/gold.py) — 金证据实际授权装配的短期结果；来源摘要只绑定原生成验证，不形成业务查询或运行身份。
    - [observation.py](application/query/observation.py) — 同一次实际查询的有界进程内观察；没有正文、真值或改变检索选择的回调。
    - [packing.py](application/query/packing.py) — 装入已授权且逐字验证的存储单元，标明须回读上下文的片段；不裁剪正文或伪造令牌数。
    - [reauthorization.py](application/query/reauthorization.py) — 对提交及历史原绑定重新核对当前元数据；不重建查询计划、不读取正文。
    - [relations.py](application/query/relations.py) — 核对完整目录关系、构建时效与实际索引负载，然后一次性完成材料 ACL 裁决。
    - [retrieval.py](application/query/retrieval.py) — 冻结精确标识分类及精确有理数融合，不访问目录、正文或模型。
    - [service.py](application/query/service.py) — 应用唯一知识查询端口；固定生产装配不接候选目标或评测开关。
  - [\_\_init\_\_.py](application/__init__.py) — 按冻结流程编排领域对象与端口，不直接访问供应商。
  - [evaluation\_definitions.py](application/evaluation_definitions.py) — 评测定义的开发草稿与单题修订，按当前操作者和受控材料读取核验后保存。
  - [evaluation\_materials.py](application/evaluation_materials.py) — 评测取样的完整片段、分页结果和受控读取端口。
  - [evaluation\_preparation.py](application/evaluation_preparation.py) — 评测拟稿共用受控来源读取；后台准备有原操作，开发草稿由定义仓储保存。
  - [evaluation\_sources.py](application/evaluation_sources.py) — 从当前授权的分析材料准备评测证据；保留实际分段、原文位置和未读游标。
  - [material\_location.py](application/material_location.py) — 材料片段的原文定位；检索装包、观测与评测拟稿共用同一范围校验。
  - [preview.py](application/preview.py) — 按当前身份、资料权利与 ACL 裁决解析材料及整份原文件的阅读权限，不要求先启用知识版本。
  - [publication.py](application/publication.py) — 推进已确认的空间发布；业务编排与页面、数据库和宿主唤醒彼此隔离。
- **[cli/](cli)**
  - [\_\_init\_\_.py](cli/__init__.py) — 知识库固定本机命令解析与一次性执行入口。
  - [build\_worker.py](cli/build_worker.py) — 运行 broker 独占、无 argv 的资料导入/索引构建共用父工作入口。
  - [database\_descriptions.py](cli/database_descriptions.py) — 知识存储说明的实例内入口；只依赖 wheel，宿主负责安装记录、镜像与作业网络绑定。
  - [kbctl.py](cli/kbctl.py) — kbctl 控制台入口；解析与执行合同由应用层唯一实现。
  - [linux\_launcher.py](cli/linux_launcher.py) — root 本机启动器控制台入口。
- **[domain/](domain)**
  - **[analysis/](domain/analysis)**
    - [\_\_init\_\_.py](domain/analysis/__init__.py) — 知识读取与分析值对象和纯投影。
    - [documents.py](domain/analysis/documents.py) — 匹配目录文件名称；任务理解、授权及正文读取由调用方负责。
    - [models.py](domain/analysis/models.py) — 知识分析边界的读取失败语义，不从诊断文本猜测永久撤销。
    - [source\_numbers.py](domain/analysis/source_numbers.py) — 提取原文数值及 UTF-8 字节位置，供运行时数值候选和待确认评测草稿共用。
    - [table\_rows.py](domain/analysis/table_rows.py) — 规范表格的可读、检索与材料文本投影；编码和原格校验由共享合同核心承担。
  - **[build/](domain/build)**
    - [\_\_init\_\_.py](domain/build/__init__.py) — 知识索引构建与发布领域合同。
    - [build\_attempts.py](domain/build/build_attempts.py) — 知识版本索引构建任务的数据库领取与阶段结果值对象。
    - [build\_broker.py](domain/build/build_broker.py) — 约束资料导入/索引构建控制容器、宿主代理与父工作容器的固定身份。
    - [build\_execution.py](domain/build/build_execution.py) — 一次向量索引构建中间结果使用的供应商中立值对象。
    - [build\_input.py](domain/build/build_input.py) — 索引构建工作器从控制存储获得的固定输入值对象。
    - [build\_inventory.py](domain/build/build_inventory.py) — 按固定二进制投影分别累计证据身份与向量写入清单。
    - [build\_reuse.py](domain/build/build_reuse.py) — 构建计算复用的固定基准与逐项结果；不携带旧授权结论或可复制的点载荷。
    - [cas\_publication.py](domain/build/cas_publication.py) — 固定新发布对象集合及其原生产者身份，不从物理目录推导业务状态。
    - [vector\_build.py](domain/build/vector_build.py) — 文档向量与一次构建任务写入使用的中立值对象。
  - **[evaluation/](domain/evaluation)**
    - [\_\_init\_\_.py](domain/evaluation/__init__.py) — 离线评测策略与目标领域合同。
    - [evaluation\_policy.py](domain/evaluation/evaluation_policy.py) — 完整评测策略原对象的身份与充分性投影；指标计算仍归离线评测器。
    - [evaluation\_target.py](domain/evaluation/evaluation_target.py) — 离线评测固定候选身份；不授予业务选版本、写入或绕过授权的能力。
  - **[execution/](domain/execution)**
    - [\_\_init\_\_.py](domain/execution/__init__.py) — 宿主执行、任务与运行结果领域合同。
    - [execution\_output.py](domain/execution/execution_output.py) — 控制容器与宿主之间的私有执行输出；公开 stdout 保留原字节和换行。
    - [local\_launcher.py](domain/execution/local_launcher.py) — 定义 Linux 本机启动器在宿主与一次性容器之间传递的最小可信身份字段。
    - [network\_policy.py](domain/execution/network_policy.py) — 知识 HTTP 传输的固定预算；运行客户端和运维投影共享，不包含连接或文件能力。
    - [one\_shot\_observation.py](domain/execution/one_shot_observation.py) — 绑定已登记的一次性任务与独立宿主读回记录；不含数据库或供应商读能力。
    - [service\_endpoints.py](domain/execution/service_endpoints.py) — 从安装级网络计划生成资料导入、索引、查询及维护的内部端点。
    - [storage\_capacity.py](domain/execution/storage_capacity.py) — 按冻结的字节与 inode 阈值裁决新导入和普通持久写，不改变空间生命周期。
    - [task\_diagnostic.py](domain/execution/task_diagnostic.py) — 绑定缺失生产者的原领取身份，由当前只读诊断核对外部事实。
    - [task\_observation.py](domain/execution/task_observation.py) — 定义一次性任务权威读回的不可变领域快照。
    - [task\_result.py](domain/execution/task_result.py) — 一次性任务的结果字段、类型和成功条件；宿主、工作器与应用核验共用同一份定义。
  - **[foundation/](domain/foundation)**
    - [\_\_init\_\_.py](domain/foundation/__init__.py) — 由多个知识库能力共同使用的稳定基础领域值对象。
    - [canonical.py](domain/foundation/canonical.py) — 领域记录共用的规范对象、自身摘要与标量校验；不依赖导入、查询或控制用例。
    - [cas\_space.py](domain/foundation/cas_space.py) — 定义知识库空间到内容寻址存储单层目录名的唯一映射。
    - [collection\_identity.py](domain/foundation/collection_identity.py) — 知识空间、构建尝试与 Qdrant 物理集合名称的映射。
    - [content.py](domain/foundation/content.py) — 内容寻址位置与固定分段使用的基础值对象。
    - [version.py](domain/foundation/version.py) — 当前知识合同身份的纯值对象。
    - [wire\_uint64.py](domain/foundation/wire_uint64.py) — 跨进程 JSON wire 使用的正 uint64 十进制文本原语。
  - **[governance/](domain/governance)**
    - [\_\_init\_\_.py](domain/governance/__init__.py) — 控制、授权、维护与删除领域合同。
    - [access\_change.py](domain/governance/access_change.py) — 从已领取任务恢复原十字段访问变化记录，保留同一规范字节和修订身份。
    - [acl.py](domain/governance/acl.py) — 导入、显式分享和正文授权共用的 ACL 规范校验。
    - [backup\_source\_inventory.py](domain/governance/backup_source_inventory.py) — 解释原来源清单的实际文件位置；不授予目录能力或证明备份已经完成。
    - [binding\_identity.py](domain/governance/binding_identity.py) — 为注册 probe 与只读消费者解析候选对象引用并投影绑定身份摘要。
    - [cas\_reclaim.py](domain/governance/cas_reclaim.py) — CAS 发布回收与已采用删除执行者的精确身份，均不接收路径或任意扫描范围。
    - [control.py](domain/governance/control.py) — 本机控制命令、操作状态与幂等身份的纯领域合同。
    - [deletion.py](domain/governance/deletion.py) — 按固定目标类型选择本地、PostgreSQL 或应用权限，再核完整删除上下文；不接收文件路径。
    - [deletion\_claim.py](domain/governance/deletion_claim.py) — 锁定删除候选与宿主领取前观察的输入；不制造已领取任务或生产者运行身份。
    - [governed\_deletion.py](domain/governance/governed_deletion.py) — 绑定已领取删除义务、治理修订与完成结果，限定应用维护窗口和内容清理范围。
    - [management.py](domain/governance/management.py) — 定义管理目录的有界读取请求；不接收 SQL、文件路径或任意筛选表达式。
    - [management\_access\_context.py](domain/governance/management_access_context.py) — 管理入口认证后交付的主体、职责及其知识访问能力。
    - [management\_catalog.py](domain/governance/management_catalog.py) — 管理目录的不可变字段投影；数据库解码和 HTTP/OpenAPI 共用这些类型。
    - [operation\_continuation.py](domain/governance/operation_continuation.py) — 知识操作接续的有限动作与结果类型，不执行宿主或业务状态裁决。
    - [outbox.py](domain/governance/outbox.py) — 一次性外部任务的领取身份与数据库完成建议。
    - [processing.py](domain/governance/processing.py) — 文件处理的业务摘要与持久阶段投影；不以宿主进程状态推断业务结果。
    - [publication.py](domain/governance/publication.py) — 空间发布的固定确认范围、阶段和停止语义；不依赖页面或运行宿主。
    - [rights.py](domain/governance/rights.py) — 保存使用依据的显式声明、空间规则与资料确认，不从上传身份推断版权归属。
    - [sftp\_binding.py](domain/governance/sftp_binding.py) — 核对受信部署提供的 SFTP 身份，异机容量与恢复能力须在目标环境验收。
  - **[import\_processing/](domain/import_processing)**
    - [\_\_init\_\_.py](domain/import_processing/__init__.py) — 资料导入、解析与处理领域合同。
    - [diagnostics.py](domain/import_processing/diagnostics.py) — 导入失败的有界业务诊断；只保存来源相对位置和稳定原因，不保存异常文本。
    - [document\_parser.py](domain/import_processing/document_parser.py) — 定义父构建任务与一次性 Docling 文档解析任务共享的固定协议值。
    - [document\_processing\_runtime.py](domain/import_processing/document_processing_runtime.py) — 定义宿主已验证制品到单次资料处理父工作的运行身份。
    - [import\_operation\_identity.py](domain/import_processing/import_operation_identity.py) — 资料处理父操作在 launcher、broker 与父容器之间共享的唯一身份。
    - [imports.py](domain/import_processing/imports.py) — 不可变资料导入包、对象身份和规范字节的纯领域合同。
  - **[query/](domain/query)**
    - [\_\_init\_\_.py](domain/query/__init__.py) — 知识检索请求、结果、规则与观察合同。
    - [models.py](domain/query/models.py) — 知识查询的内部候选、阈值和元数据记录；不定义第二个应用查询协议。
    - [observation.py](domain/query/observation.py) — 一次查询产生的不可变观察值；不采集数据、不调用应用或宿主适配器。
    - [rules.py](domain/query/rules.py) — 同一项目制品冻结的精确标识与公开来源标签规则，不接受运行时提示或自定义表达式。
    - [source\_freshness.py](domain/query/source_freshness.py) — 构建时核定资料全集并封存摘要；读取时核对该版本的固定成员，不补造实时授权。
  - [\_\_init\_\_.py](domain/__init__.py) — 知识库值对象、固定允许状态与不依赖基础设施的纯规则。
  - [agent\_tools.py](domain/agent_tools.py) — 知识工具的单窗资料容量，由知识域拥有；它不限制模型的回答或重查步骤。
- **[evaluation/](evaluation)**
  - [\_\_init\_\_.py](evaluation/__init__.py) — 纯离线评测输入、标准证据与计分；不依赖应用编排、宿主适配器或会话存储。
  - [aggregation.py](evaluation/aggregation.py) — 汇总同一次运行的查询计划、检索与访问、依据标准证据生成回答和端到端问答评测结果；缺输出、评阅或标准时拒绝通过。
  - [axis\_result.py](evaluation/axis_result.py) — 保存逐样本实际轴观察并核完整执行库存；不保存正文、不推导通过、不补缺失分母。
  - [calibration.py](evaluation/calibration.py) — 从冻结开发标签与实际特征选取阈值；真实重放和受信记录发布由调用流程负责。
  - [calibration\_execution.py](evaluation/calibration_execution.py) — 校准采集与重放的有界结果；逐项绑定冻结标签，只有完整安全重放才能形成发布证据。
  - [dataset.py](evaluation/dataset.py) — 离线冻结数据集的原字节读取与资格核对；不下载资料、推断业务身份或生成通过证明。
  - [dataset\_assets.py](evaluation/dataset_assets.py) — 评测题集的不可变定义、对象目录、内容校验与逐项装载。
  - [dataset\_revisions.py](evaluation/dataset_revisions.py) — 修订评测题目、增删开发样本并合并版本草稿，保留原证据与修订前驱。
  - [drafts.py](evaluation/drafts.py) — 从已授权的原文片段拟定摘录样本；草稿不包含操作者确认、运行结果或代表性证明。
  - [ending.py](evaluation/ending.py) — 构造评测结束候选并分别报告版本结论与交付证据；不执行结果采用、授权读取或宿主清理。
  - [evidence.py](evaluation/evidence.py) — 按原始业务定位映射标准证据；不以实现点标识、文本相似度或人工补分替代映射。
  - [execution\_input.py](evaluation/execution_input.py) — 知识评测的最小执行描述；宿主与应用共用，持久资料和身份配置按原引用读取。
  - [metrics.py](evaluation/metrics.py) — 冻结证据包的确定性指标；分组分母和正文数值核验不由模型得分决定。
  - [numeric.py](evaluation/numeric.py) — 数值评分同时核正文值与完整业务元组；正确 fact\_id 不能替代实际文字中的数值。
  - [policy.py](evaluation/policy.py) — 从固定合同公式与实际候选输入形成唯一完整评测策略，不发布通过结论。
  - [preparation.py](evaluation/preparation.py) — 评测拟稿的固定受理身份；后台只保存准备描述与结果，状态归原操作记录。
  - [query\_observation.py](evaluation/query_observation.py) — 独立核对同次查询的真实读序与原排名；不执行查询、补授权或制造验收结论。
  - [records.py](evaluation/records.py) — 保存可继续评阅的实际轴结果；读取原观察不会重新调用模型或制造评测结论。
  - [review.py](evaluation/review.py) — 绑定评阅事实、执行方式与责任账户；内容或规则变化时保留待评阅状态。
- **[ports/](ports)**
  - [\_\_init\_\_.py](ports/__init__.py) — 知识库应用层依赖的供应商中立端口。
  - [analysis.py](ports/analysis.py) — 资料读取依赖的目录、当前授权核验与原版本正文端口；不读取应用任务数据库。
  - [application\_maintenance.py](ports/application_maintenance.py) — 应用维护交接原任务与有界密封证据，宿主身份解析由注入的适配器负责。
  - [build\_attempts.py](ports/build_attempts.py) — 索引构建任务领取、心跳和阶段提交使用的窄端口。
  - [build\_broker.py](ports/build_broker.py) — 声明控制容器提交资料导入或索引构建权威绑定的窄端口。
  - [build\_finalization.py](ports/build_finalization.py) — 构建撤权后，控制面只读快照与版本规范正文核验所需端口。
  - [build\_input.py](ports/build_input.py) — 索引构建工作器分页读取固定输入的窄端口。
  - [build\_materials.py](ports/build_materials.py) — 向量索引构建读取规范正文和生成证据单元的窄端口。
  - [build\_reuse.py](ports/build_reuse.py) — 读取构建尝试固定基准的计算结果；目标集合写入由向量写入端口承担。
  - [content.py](ports/content.py) — 内容寻址存储和固定正文分段依赖的窄端口。
  - [content\_task\_broker\_host.py](ports/content_task_broker_host.py) — 宿主内容任务 broker 驱动固定 Docling/ClamAV 子任务的窄端口。
  - [control.py](ports/control.py) — 控制操作、数据库目录迁移与内部调度的供应商中立端口。
  - [document\_processing.py](ports/document_processing.py) — 来源文件扫描与隔离解析使用的供应商中立端口。
  - [embedding.py](ports/embedding.py) — 单文本嵌入服务嵌入的无连接端口、响应和受控失败；构建与查询共同消费。
  - [errors.py](ports/errors.py) — 知识端口的中立读取和提交失败，恢复动作由实际调用阶段决定。
  - [evaluation.py](ports/evaluation.py) — 离线执行器的受信运行及只读目录能力；不是应用知识查询端口，不授予 Docker 访问。
  - [evaluation\_preparation.py](ports/evaluation_preparation.py) — 评测拟稿沿原操作接受、独占执行和接续，不拥有另一个任务调度器。
  - [evaluation\_storage.py](ports/evaluation_storage.py) — 在知识控制库保存评测定义、观察及结构化正文；目录读取与逐次授权的正文读取分开。
  - [imports.py](ports/imports.py) — 资料导入应用需要的不可变文件、处理工作器与最终目录端口。
  - [local\_launcher.py](ports/local_launcher.py) — 声明 root 本机启动器唯一允许触达的宿主能力。
  - [management.py](ports/management.py) — 向受信管理入口交付控制、预览与独立评测端口；具体仓储由组合根创建。
  - [one\_shot\_observation.py](ports/one_shot_observation.py) — 声明已登记一次性任务独立读回的上下文绑定端口。
  - [operation\_authority.py](ports/operation_authority.py) — 后台采用结果前核对原受理主体；认证事实仍由各入口自己的身份源提供。
  - [outbox.py](ports/outbox.py) — 外部任务数据库领取、独立观察与副作用执行端口。
  - [preview.py](ports/preview.py) — 管理预览与评测共用的有界目录读取端口和快照；不提供正文或执行授权裁决。
  - [processing.py](ports/processing.py) — 文件处理的有界读取端口；实现必须按当前主体重新核验空间及操作可见性。
  - [publication.py](ports/publication.py) — 空间发布持久化与后台接续的窄端口；事务原子性由存储适配器负责。
  - [query.py](ports/query.py) — 唯一知识查询服务的内部依赖，不定义应用可调用的第二个查询端口。
  - [storage\_capacity.py](ports/storage_capacity.py) — 读取实际持久数据文件系统的即时剩余容量，不创建资源或发出空间变更。
  - [task\_observation.py](ports/task_observation.py) — 声明从登记外部系统独立读取一次性任务结果的通用端口。
  - [vector\_build.py](ports/vector_build.py) — 文档向量生成和构建集合写入的供应商中立端口。
- **[workers/](workers)**
  - [\_\_init\_\_.py](workers/__init__.py) — 知识资料一次性隔离工作任务入口。
  - [access\_change\_publish\_once.py](workers/access_change_publish_once.py) — 以固定文件消费访问发布任务，唯一 Restic 适配器执行写入或独立只读回验。
  - [attachment\_image.py](workers/attachment_image.py) — 在隔离进程内生成完整的会话图片识别副本。原件及其摘要由会话存储保管。
  - [chart\_evidence.py](workers/chart_evidence.py) — 读取 OOXML 原生图表的系列及点位。只跟踪静态内部来源，保留字面量、缓存和原格的区别。
  - [content\_task\_broker\_once.py](workers/content_task_broker_once.py) — 按当前发布选择运行一次宿主内容任务 broker。
  - [deletion\_once.py](workers/deletion_once.py) — 按密封目标分派本地、知识 PostgreSQL 与应用维护，分别生成执行结果或独立观察记录。
  - [docling\_ooxml.py](workers/docling_ooxml.py) — 为锁定 Docling 后端提供等价的 OPC 部件视图；原件与原格身份始终保留。
  - [document\_parser\_once.py](workers/document_parser_once.py) — 在无网络的一次性 Docling 容器中消费一个稳定 FD，并返回认证结果。
  - [document\_passages.py](workers/document_passages.py) — 将原文切成可引用的片段，保留位置和下一次读取的起点。
  - [document\_tables.py](workers/document_tables.py) — 按 Docling 单元格生成带表头的完整行组，并以页序、版面和标题识别 PDF 续表。
  - [office\_document.py](workers/office_document.py) — 读取会话 Office 原件中的段落、单元格、图表和插图，保留其部件位置。
  - [one\_shot\_files.py](workers/one_shot_files.py) — 集中单次任务的固定文件读取、结果编码和原子发布，不解释业务成功条件。
  - [pdf\_document.py](workers/pdf_document.py) — 读取 PDF 原生文字并渲染可定位的整页或图像区域，供会话和知识导入使用。
  - [pdf\_envelope.py](workers/pdf_envelope.py) — 核对 PDF 最终交叉引用区段与文件尾；正文流中的标记不参与修订判断。
  - [pdf\_links.py](workers/pdf_links.py) — 在原 PDF 页和注释矩形中读取静态 URI 链接，不渲染、不 OCR、不访问目标。
  - [pdf\_prose.py](workers/pdf_prose.py) — 识别无图形、无分栏、逐行绘制的原生 PDF 文字；其他版式交回布局管线。
  - [pdf\_resources.py](workers/pdf_resources.py) — 识别无需资源的空白页，仅补齐解析视图，不重写 PDF 原件或忽略语法告警。
  - [qdrant\_control\_once.py](workers/qdrant_control_once.py) — 执行冻结的五种 Qdrant 单次控制动作及其独立权威读回。
  - [visual\_document\_once.py](workers/visual_document_once.py) — 由会话解析宿主启动。按材料类型预载解析器，再关闭文件访问、网络与创建进程的能力。
  - [word\_table\_locations.py](workers/word_table_locations.py) — 按 Word 原件的表格网格定位文字，保留嵌套表、横向跨度和纵向合并。
  - [xlsx\_display.py](workers/xlsx_display.py) — 根据工作簿样式和纪年还原可核对的单元格显示。未解释的样式保留底层值和格式。
  - [xlsx\_provenance.py](workers/xlsx_provenance.py) — 核对 Docling XLSX 表格与原生单元格来源，补齐遗漏坐标但不推断业务数值。
- [\_\_init\_\_.py](__init__.py) — 知识库合同的实现命名空间。
- [composition.py](composition.py) — 知识库本机控制、资料导入、索引构建及查询会话的唯一资源装配入口。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
