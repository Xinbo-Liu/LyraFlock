# 部署控制面架构契约

部署时，哪些信息由管理员提供，哪些由系统计算，哪些操作必须一起提交？本文逐项说明这些规则。部署程序、运维手册、配置参考和测试应当遵循
同一套规则。如果缺少输入、无法确认各项输入是否匹配，或不同来源的证据互相矛盾，请停止操作。

<a id="事实归属"></a>

## 各类部署信息以哪里为准

| 事实域               | 权威定义                                                                                                              | 直接派生或校验方                                           | 一致性要求                                                                                                   |
|----------------------|-----------------------------------------------------------------------------------------------------------------------|------------------------------------------------------------|--------------------------------------------------------------------------------------------------------------|
| Python 运行时        | `release/current.json` 的工具链身份                                                                                   | 项目元数据、锁文件、供应链镜像、启动入口                   | 同一 release 的管理、应用与容器匹配其精确版本；不同 release 保留各自的登记解释器                             |
| 应用配置             | Settings 字段元数据                                                                                                   | Profile、resolved env、运行预检、配置参考                  | 字段、默认值、输入语义与部署暴露方式同步传播                                                                 |
| 部署输入             | `DeploymentInputSpec`                                                                                                 | Profile 解析、plan、构建配方、resolved env                 | 操作者字段、派生字段与禁填字段保持互斥                                                                       |
| Secret 与 TLS        | `DeploymentSecretBinding`、`DeploymentTlsBinding`                                                                     | Settings 文件入口、Compose、权限预检、Profile 导入         | 宿主键、容器入口、文件名、挂载、权限和大小上限来自同一绑定                                                   |
| TLS 公共身份         | `lyraflockEdgePublicIdentity/v2`、`DeploymentEdgePublicIdentityBinding`                                               | plan、证书状态、PKI、readiness、边缘探针                   | 外部 IPv4 与宿主本地监听独立；服务环境不接收二者或宿主发布端口                                               |
| 应用运行目录         | `agent_contracts.deployment.runtime_layout`                                                                           | Compose、存储初始化、运行验收                              | 可写目录、只读锁和物理存储位置按类型化绑定投影                                                               |
| 部署控制目录         | `DeploymentLayout`                                                                                                    | plan、run、release、candidate、evidence、锁和索引          | 所有路径从一个规范绝对根派生，反向归属按布局投影唯一匹配                                                     |
| 服务与网络拓扑       | `runtime_topology.json` 及类型化加载器                                                                                | plan、Compose、候选网络选择、边缘 MSS 修正、冲突检查、验收 | 正式与候选 driver、子网、bridge 网关、来源 `/32`、服务地址、端口、角色及候选快速探针间隔来自同一拓扑合同     |
| 边缘生命周期         | `runtime-policy.json` 及类型化加载器                                                                                  | promote、status、边缘安装                                  | unit、安装路径、启动顺序、TLS 与正式 Compose 覆盖路径逐项一致                                                |
| release 身份         | `release/current.json` 与 `DeploymentReleaseInputSpec`                                                                | plan、快照、活动合同摘要、Schema 规划                      | 目标构建输入与活动运行输入按各自职责摘要，不互相替代                                                         |
| 镜像、服务运行与配方 | `DeploymentImageSpec`、`DeploymentGatewayCommandSpec`、`DeploymentComposeRuntimeSpec`、类型化供应链清单、构建配方规格 | 镜像构建、Compose 语义校验和身份验收                       | 入口、内部环境、可写 tmpfs、验收命令、健康探针、资源限制、tag、OCI 标签、基础镜像/源码工具和配方摘要同时匹配 |
| 模型提供方配置       | 组合根用途目录、模型提供方注册表、Settings projection 元数据                                                          | composition、preflight、错误来源定位                       | 依赖字段按强类型用途发现，不按名称或字符串片段推断                                                           |
| 公开命令             | `DeploymentCommandSpec`                                                                                               | argparse、帮助、处理器、确认规则                           | 命令名、参数、副作用和处理器只登记一次                                                                       |
| 操作者运维边界       | `operator_control`                                                                                                    | 部署、状态、历史、日志、诊断、备份、迁移、轮换和支持包     | 只在已登记的实例和授权范围内执行                                                                             |
| 候选与发布阶段       | `DeploymentPhaseSpec` 注册表                                                                                          | 调度、续跑、证据验证、inverse                              | journal 只能保存阶段图的合法前缀和唯一进行中阶段                                                             |
| 运行状态             | `DeploymentRunStatus` 与 run journal                                                                                  | candidate、promote、status                                 | run 记录事务事实；索引只登记对象身份，不保存或推断运行状态                                                   |
| 备份 catalog 与并发  | 应用 PostgreSQL 备份绑定、宿主备份 CLI、实例运维锁                                                                    | status、predeploy backup、list、verify、prune              | 目录读取、制品验证与清理共用非阻塞排他锁；删除预览摘要漂移时零删除                                           |
| 项目构建缓存         | plan 的 builder 合同与供应链 BuildKit digest                                                                          | candidate build、doctor、发布后 LRU 清理                   | 专用 builder 无公开端口；不得清理默认或其他项目缓存                                                          |
| 应用数据库结构准入   | 发布清单声明的存储结构版本与活动实例登记                                                                              | 状态查看、发布前校验                                       | 结构不一致时保全原实例并停止安装                                                                             |

跨语言文件仅保存其语法必须承载的投影。生成器负责可生成内容；无法直接生成的 Compose、Docker、
systemd 和边缘策略字段由语义校验器反向核对上述权威定义。

## 数据库基线与数据保全

维护方案由实例的实际用途与数据保留要求共同决定；实例名、服务器名称或目录中的 `production`
不能代替对业务数据及恢复要求的判断。部署与数据保留授权覆盖其范围内的必要步骤；未获授权的数据
丢弃、凭据轮换或范围扩大须单独确认。

安装从新目录、独立账号和密钥、空库及空存储开始。发现已有发布、活动库、未知目录占用或不明运行对象时，
停止安装并保留现场。首个正式发布版本是后续升级基线。

恢复只接受当前版本、身份匹配、通过完整性验证的备份。使用独立空目标完成结构、持久格式和治理记录核验，
再由存储管理流程接纳并发布。恢复不会授权清空已有存储、替换在用实例或轮换其他环境的凭据。
执行顺序、验收与恢复条件见[数据库基线与数据保全](OPERATIONS.md#数据库基线与数据保全)。

控制面校验当前 plan/run 的内容摘要、规范路径、索引、状态、公共身份及运行策略。
维护入口须来自本次登记的应用快照。运行记录用于审计本次安装和恢复同一事务。

## 当前输入与登记历史

物理布局与 plan、run、index Schema 独立。当前 plan 按中央输入规格冻结全部机器输入摘要，包括公开面策略。
已登记 release 的机器输入只使用快照清单登记的规范路径，并核对普通文件身份与内容摘要；其他目录下的
同名文件不能替代缺失的规范路径。运行策略和拓扑读取已核验的冻结实例投影，材料缺失或不一致时拒绝读取。
控制面不扫描目录或猜测替代路径，也不接受未登记路径覆盖快照事实。

## 配置与计划数据流

1. `profile-import` 只把操作者提供的完整 env 转换为稀疏 Profile；输入文件及其登记的 Secret/TLS
   文件不得作为输出目标，也不进入 plan 或 candidate。完整 resolved env 只由 Profile 与 plan 生成。
2. Profile 只保存操作者事实。commit、构建时间、项目名、镜像 tag、存储实例和候选网络由 plan 派生。
   `APP_PUBLIC_BINDINGS` 仅供控制面发布精确宿主地址端口对，不注入服务；外部调用 IPv4 集合
   存放在 Profile 指向的 TLS 根下的版本化公共身份文档。`env.template` 对派生职责只保留空键；Compose
   也不提供默认值。
3. `plan` 根据 Profile、源码或标准包及知识实例绑定生成首装计划。源码绑定构建配方和源码树，
   标准包绑定描述及载荷摘要。两种输入均执行同一候选验收和安装阶段。计划分别分配候选与正式数据库身份。
   已有活动发布或正式存储绑定会触发 `DEPLOYMENT_BASELINE_AMBIGUOUS`。属于未完成安装的材料仅允许沿原计划恢复。
4. `candidate` 消费调用方已经展示的 plan，在部署锁内逐字节复核后持久化 release 载荷快照、受控运行
   材料和 `lyraflockDeploymentRun/v4` journal。它完成镜像、隔离网络、空应用 PG 数据库、backend、临时 TLS
   边界和无凭据 401 验证，再在候选网络中运行镜像 self-check。自检连接候选 PostgreSQL，以合成认证、
   受控模型按本轮可见能力调用固定样本插件，必要时先展开目录。自检核对一次实际读取、依据声明、公开卡片及完整数据。回执固定绑定 backend image、配置、Catalog、
   supported 与 active 摘要；备份启用时另创建并验证全量制品，关闭时记录状态与绑定摘要。
   该阶段使用模型替身。
5. self-check 通过且候选清理完成后才进入 `candidate_passed` 并生成
   `lyraflockDeploymentPromotionReadiness/v3`。检查覆盖镜像、适用的 builder、Compose、TLS、空存储和登记记录。
   正式入口启动后，在 `new_release_accepted` 实测 TLS 身份、路由和未认证请求的拒绝响应。
   readiness 不证明实际模型服务在线。人工 `lyfk deploy`
   在第一次正式 mutation 前只接受一次 `PROMOTE_<plan-id>`，并把确认事实与 plan digest 持久绑定。
6. 确认后在部署排他锁内复核计划、公共身份、镜像、登记摘要和本实例归属。证据漂移时停止执行。
   创建正式存储前持久化安装意图。第一次启动边缘服务前写入提交点。
7. `promoting`、`committed_needs_attention` 和提交点前未完成清理的事务只沿唯一原计划续作。
   已确认的安装不再要求重复确认。已完成安装须核对完整终态后幂等返回。
8. `lyfk status` 提供 `deployment_kind`、`deployment_status`、`deployment_self_verified` 和
   `installation_assets`。诊断只核对本实例当前安装的运行材料、镜像与实际容器。
   模型可用性与业务验收见[工作台验收](OPERATIONS.md#工作台验收)。

plan、run 和部署事务 evidence 通过规范摘要、稳定对象 ID 或受控引用绑定输入。Secret 和配置原值禁止写入这些记录。
排障时按 Trace 查询已登记的引用、阶段、数量及有界异常，用户正文和业务 DTO 位于诊断记录之外。stdout 和运维读取入口共用凭据转换器，对受控排障字段中的 Secret、token 和认证材料作替换。

## 事务与失败边界

### 实例归属

Profile v4 保存 `DEPLOY_COMMAND_NAME` 和正式 `DEPLOY_NETWORK_CIDR`；默认名称为 `lyfk`，默认子网取自
拓扑模板，冲突必须显式改配。命令名限定安全文件名，子网限定 RFC 1918 IPv4 `/24`，不接受任意容器地址覆盖。
实例身份仅由规范 `DEPLOYMENT_ROOT` 派生，移动根不是支持的迁移方式。

Profile 保存操作者输入，策略模板定义边缘生命周期，拓扑模板定义服务角色、地址偏移和候选网络。
控制面据此生成实例 binding、策略及拓扑，纳入 plan 摘要并随 release 冻结。投影不修改源码模板，也不根据
安装结果回填期望值。读取边界 `control_plane.instance` 核验冻结 Profile 与完整实例材料，策略、拓扑、
容器/网络标签和安装入口使用同一归属结论。当前 Profile 的绑定缺失或投影字节不一致时拒绝读取；
候选物化尚未写入 Profile 时，须以完整绑定证明身份。只有尚无 Profile、快照清单和实例材料的源码目录
可读取源码模板；不受支持的 Profile 或缺失的实例材料均不能转入该路径。

活动指针、安装策略和 runtime 位于实例根的 `control/`；稳定 unit、ACL 链及 Docker 标签由实例 ID 派生。
Compose 项目使用 release 身份。正式子网、gateway/backend 地址及 trusted proxy 来自同一实例拓扑投影。
首装核对本实例资源、显式同机保护清单及真实端口、路由和子网冲突，其他实例存在本身不构成冲突。
保护清单由 root 管理，全文摘要进入计划身份，候选与首次启用持锁复核；同根、互相包含的目录、
命令、端口或重叠网络均拒绝。运行和恢复均核验精确对象，不按前缀接管或清理。
实例入口及活动指针始终属于各自部署根，不能迁入另一实例控制目录。

活动运维通过安装入口、显式部署根或 Profile 选择实例，数据、Secret 与 TLS 路径取自活动 release 的
冻结 Profile。`deploy --profile` 则使用显式 Profile 的待发布配置生成 plan；省略 Profile 时沿用活动配置。
两类输入分别用于活动运维与发布请求，不能相互替代。完整与快速状态共用实例 unit 投影及存储绑定判定，
活动代次和完整物理路径必须与该 release 的运行环境一致；仅存在一个 active 存储记录不足以证明健康。
status 与 history 在采集前后分别核对活动指针。指针和登记索引独立变化；任一发生漂移均拒绝返回混合结果。
查询不持有覆盖整次采集的部署锁，目标切换后由操作者重新查询。

首次安装前检查宿主与实例两处命令名称。恢复时验证已登记入口的源码、解释器、部署根和安装身份。
未知程序、跨实例入口或身份漂移一律拒绝覆盖。

实例部署锁之后才可获取短期宿主协调锁；命令发布、网络创建、unit 材料及防火墙 mutation 在短锁内，构建与
健康等待在短锁外。锁文件不删除，不增加全局实例注册表、默认实例切换或常驻管理进程。

实例 ACL/MSS 位于已核验且不冲突的实例规则之后、
可能绕过本实例检查的规则之前；校验唯一性、有效顺序和前置绕过。不能证明安全位置或既有链归属时零修改，
清理先核验链正文与全部跳转/goto 引用，再以表内原子事务删除自身精确链、跳转和 MSS 规则。
未知或空链不能仅凭名称被认领；filter 已删除而 MSS 尚存时可继续精确回收，不扩大到其他实例规则。

应用实例隔离不扩展知识库的消费者合同：正式和候选查询槽仍各自唯一，被其他消费者占用时拒绝，不接管、
不变更知识库安装身份、来源授权或存储结构。

### 持久化与并发

- 控制目录和文件必须位于规范、无链接、权限符合合同的完整目录链。
- 计划、journal、索引和证据采用同目录原子替换，并同步文件与父目录元数据。
- 正式事务的 journal 写前记录失败时，尚未开始的阶段不执行 inverse；已有完成前缀仍按原阶段图恢复，
  首装提交点后保留运行态与数据。
- 部署锁为非阻塞排他锁。确认后的 candidate 重算、正式证据复核、服务动作和 inverse 均位于锁内。
- 备份状态、list、verify、prune preview 和 prune 从活动应用绑定取得已登记的宿主备份配置，
  使用受管 Python 执行固定 CLI。目录读取、创建、验证、恢复演练和清理共用非阻塞排他 `operation_lock`；
  只有创建备份需要冻结登记写方，日常目录读取和制品验证不停止 backend。catalog 摘要绑定登记目的中的
  `.pgfull.aesgcm` 密文、独立回执和文件身份；未解密不宣称制品已验证，未知条目进入异常计数并阻止清理。
  临时明文、回执和恢复候选分别使用绑定中登记的独立根。正式发布前备份还处于部署排他事务内。
  备份关闭时记录 `disabled` 和应用绑定摘要，显式备份命令返回 `POSTGRES_BACKUP_DISABLED`。
- run journal 保存事务状态；索引只登记 plan、release 和 candidate 对象身份。读取到登记身份、Schema
  或 journal 状态合同不一致时返回稳定诊断，不能从索引推断运行状态或活动 release。
- `promoted` 须绑定当前计划及索引、完整阶段和期限、正式存储、网络、运行对象及提交点，进行中标记必须清空。
- 重试已完成安装时先复核终态与索引归属，再读取既有记录，不重放执行阶段。

### 候选与清理

- 候选只操作 plan 登记的 Compose 项目、网络、候选根和镜像，不使用名称前缀搜索。
- 源码候选镜像通过 plan 登记的专用 `docker-container` Buildx builder 构建并 `--load` 回本机 Engine；
  Buildx 版本、BuildKit 完整 digest、内置 Dockerfile frontend、driver 和无公开端口身份均核验通过。
  Buildx 自动登记的 daemon `network.host` 可申请 entitlement 只作为精确容器身份被核验；正式 build argv
  不传 `--allow network.host`，构建步骤不取得该能力。
  context 单文件复制到嵌套目标时必须使用由工具链合同精确登记的 symbolic mode：叶文件保持既定权限，
  缺失父链由锁定 frontend 以目录默认权限建立；容器 smoke 在递归前反向核对应用目录所有权与 `0755`。
  构建使用 plain 进度、3600 秒硬期限、600 秒无输出期限和交互式 60 秒脱敏心跳；任一输出流新字节
  刷新 monotonic 活动时间，非 TTY 与 JSON stdout 不接收心跳。
  Engine registry mirror 经过 HTTPS URL 闭集校验后只用 root-only 临时配置注入；Docker 未配置
  mirror 时投影为空集合。容器内配置由 status/doctor 反向比较且不输出地址；配置漂移只允许在身份
  核验通过后保留专用缓存重建。默认 builder 缓存查询失败与遗留缓存存在分别告警，均禁止自动清理。
  同一已核验身份的 BuildKit 容器须绑定动作前后相同的 SandboxID/Key。宿主和容器均需默认 IPv4
  路由规则及唯一默认路由；宿主所选路由指标与出口链路给出本地上限。容器有效出口优先采用显式
  RTAX_MTU，否则采用接口 MTU。candidate 仅在无显式路由 MTU 且需要收窄时降低该容器接口，保留
  更低限制；无法以接口调整满足上限时拒绝。`buildkit0` 大于有效出口时，mangle `FORWARD` 必须有
  唯一精确的首条 `TCPMSS --clamp-mss-to-pmtu`；仅缺失规则可补齐，陈旧、近似、重复或非首规则拒绝。
  每个动作复核原路由、接口与规则快照，失败仅逆向恢复唯一差分；共享 bridge 不受修改。
  readiness、status 与 doctor 只读核验。这份证明限于所选 IPv4 默认出口，不覆盖远端路径 MTU。
- 标准包候选核验包内声明的镜像归档，按固定内容 ID 导入，源码构建与 builder 检查记为 `not_applicable`。
  它仍接受同一镜像角色、构建族绑定和运行验收；不伪造 Git 工作树，也不重新构建已冻结镜像。
- 镜像构建或导入后先核验冻结标签及构建族绑定，把精确内容 ID 持久化到 journal，再按该 ID 执行运行检查。
  身份登记与阶段通过证据分开：运行检查失败仍可按原 ID 核对清理归属；重试复用镜像时再次执行运行检查。
  未登记内容 ID 的镜像保留原始证据，不按现存 tag 推定归属或补写 journal。
- 阶段失败先执行登记 inverse，再投影最终 journal 状态；索引写入失败不得阻断资源清理。
- 外部命令并发排空 stdout/stderr，每流保留最多 16 MiB 前缀及独立的有界失败尾部窗口；
  成功输出被截断或管道未完整读取并关闭时不得消费部分结果。命令失败在任何 inverse 或资源清理前写入
  有界脱敏摘要；不得持久化 argv、环境或原始 stderr。
- 递归清理前复核目标、允许父目录、完整父链和目录项身份。POSIX 运行时必须提供抗链接竞态的
  `shutil.rmtree` 实现。
- 清理失败保留候选对象、inflight phase 和稳定诊断，不把残留资源记为已删除。
- 清理完成后，该阶段的缺失证明取代同一候选运行域的临时文件和容器证据；续跑只复核仍应存在的
  release、镜像、验收文件和清理证据。
- 删除候选重目录前必须按登记 candidate 引用派生精确 Compose 项目，并证明其容器和网络均不存在；
  查询失败或发现残留时零删除，也不根据目录名猜测并代删对象。
- 安装完成后不自动删除其他计划的发布材料、镜像、缓存或数据库。

### 首次启用与中断恢复

- 安装资格检查使用候选验收证据、镜像身份、部署根、监听端口和存储现状。
  源码构建还要核对专用 builder。检查不会启动正式容器，不会创建正式数据库。
- 计划冻结除本计划以外的登记摘要。首次执行和恢复均检查本计划归属。
  即使候选和正式存储属于同一实例，也必须按正式存储的独立引用复核实际绑定。
- 安装阶段遵守登记的命令期限，故障清理的单条命令最长 180 秒，阶段期限更短时以阶段期限为准。
  所有正式材料只取自本次验收的快照。网络、容器、入口及存储操作须有本计划的精确归属证据。
- 正式存储只在确认后初始化并与本次安装记录绑定。
  同一 owner intent 允许接续 `empty revision=0` 的控制目录、同身份的生产 `preparing`，或同身份
  `source=empty` 的 `prepared`、`publishing`、`active`。`preparing` 使用原 binding、插件输入及当前
  revision 续作 `prepare-empty`；`prepared` 与 `publishing` 使用当前 revision 继续 `promote`。
  `publishing` 按原数据库回执对账，`active` 只补齐宿主绑定，不重复准备或发布。
  非零 EMPTY 表示首装基线已变化，不沿旧意图重新创建；保留冻结 plan/run 和存储，按既有调和流程核清。
  commit point 前 inverse 仅删除本 plan 创建且身份完全匹配的运行对象，正式存储不删除；commit point 后
失败保持 `committed_needs_attention`。保全运行对象与数据，修复原因后继续原安装。
- 运行 backend 提供原物理 network ID。`created` 或 `exited` gateway 的 Docker 运行投影可能没有
  `NetworkID`，此时其稳定生命周期、网络名和角色 IPAM 必须与 backend 冻结的原网络逐项一致；实际
  启动后再以精确网络端点核验同一 ID。不得因停止态字段为空而按名称寻找或创建替代网络。
- gateway journal 同时绑定容器 ID、镜像、restart count 和稳定生命周期状态；阶段启动或停止
  gateway 后立即以实际状态替换上一阶段投影，终态不得保留已被后续动作取代的 `created` 证据。
- 安装时先配置本实例 ACL 和 MSS，再启动后端。首次启用边缘服务前持久化提交点。
  检查 TLS、网关路由、登录边界和运行绑定，观察期间按登记时刻复核日志与重启计数。
- 证书材料状态检查按活动 release 的 backend 入口合同授权，使用该 release 已登记 backend 容器的精确镜像执行内置
  探针，只读挂载叶证书和私钥；该只读状态不依赖 plan/run 中的 operations 镜像登记。一次性探针显式
  使用 Python 入口和 root 身份，在无网络、只读根、去除全部能力后仅恢复 `DAC_READ_SEARCH`；
  应用模块、配置、env、Secret 与凭据不得覆盖。正式 TLS 边缘探针执行 target operations 镜像内的当前
  实现，并只共享已核验网关的网络命名空间。

## 派生与一致性边界

- Settings 部署字段元数据同时驱动运行配置投影和配置参考；Profile、resolved env 与预检消费同一字段
  语义，无法完整核验的输入在读取边界失败。
- Secret、TLS 和公共身份绑定共同驱动 Settings 入口、Profile 导入、Compose source/target、宿主权限
  预检和文档投影。
- 应用持久运行目录由 `runtime_layout` 唯一登记，供 Compose 和存储初始化读取；服务内部 tmpfs 及其固定
  环境由 `DeploymentComposeRuntimeSpec` 登记并反向校验，控制器不维护目录名称副本。
- 正式投影、候选 bridge 网关及其来源 `/32`、角色地址、可信代理、边缘绑定和验收都从类型化拓扑
  计算。启动前检查部署网络、路由及监听端点无冲突。运行后按物理身份复核网络与端点集合。
- 阶段注册表、Compose 服务字段闭集、配方摘要和镜像闭集共同消费 `DeploymentImageSpec` 及其
  `DeploymentComposeRuntimeSpec`，不另建镜像职责或常驻资源清单。
- 外部镜像和源码构建工具由供应链清单及类型化绑定登记；发布校验器、控制器和工具链共享同一个解析
  结果，不各自维护格式或版本提取规则。
- 命令和阶段分别由对应注册表登记；解析、调度、恢复和 inverse 不建立按名称分派的第二路径。
- 宿主外部命令的环境只从已校验 runtime policy 的 `systemd.control_path` 生成；Docker、Git、路由、
  systemd、iptables 与独立日志进程共享同一 `PATH`、固定 UTF-8 locale 和
  `DOCKER_CONTEXT=default`，不继承调用者的 Docker endpoint、代理、Python 路径或其他变量。
  PATH 每个目录及祖先必须证明无链接、由 root 独占且不可由 group/other 写入；受控 executable 从
  PATH 首个已存在候选开始，可以穿过 root 管理的 alternatives 链和 merged-/usr 目录别名，但每一级
  链接和实际目录都必须继续证明同一信任属性，最终规范文件必须回到原登记 PATH 闭集。解析不会把目录
  别名升级为 PATH 条目，也不会跳过首个不受信候选；随后按 PATH 首命中绝对入口启动并保留多调用
  applet 名称，最终物理文件只承担信任证明，无法证明时零
  命令执行。宿主工具总闭集由安全 runtime 唯一登记，角色边界只能进一步收窄；最终进程边界不接受
  调用方提供的绝对可执行路径。
  `CURRENT_PYTHON` 原语固定使用控制面解释器身份，可接收控制面生成的完整隔离环境，但不读取宿主
  PATH 信任事实；其他原语的环境覆盖在启动前失败关闭。
- Operator 安装只接受当前 runtime policy 显式登记的 source、executable 和 contract probe；不得从
  文件存在性推断命令能力或猜测默认目录。inverse 只删除带安装器标记且快照未漂移的受管入口，拒绝
  覆盖或删除同名非受管文件，并在同版本事务失败时恢复原制品。写入安装材料及首装 inverse 终验时，
  所有 edge unit 的 `systemctl is-active` 必须以正退出码结束，且标准化输出精确属于
  `inactive|failed|unknown`；空输出、未登记文本、成功退出、信号终止和活动或过渡状态都不能证明 unit
  非活动。已安装边缘的状态查询同时核对退出码：`active` 对应零，其余登记状态对应正退出码。
  查询可显示过渡态，阶段检查的实际与预期状态都必须稳定，不能将“尚未 active”解释为停止完成。
- 工作台后端日志从 systemd 登记的专用 journal 读取，按服务单元精确过滤。服务名由项目的
  `tool.lyraflock.operator.workbench-log-unit` 配置，`--follow` 在同一次读取中衔接历史与新增记录。
- 容器日志查询由 [`operator_control`](operator_control.py) 解析活动 release 和登记容器；
  [`log_streams`](log_streams.py) 负责参数校验、管道采集、事件投影与进程、线程回收。
  日志合同由中央 Compose 运行规格登记；模板语义校验、plan、doctor 和运行容器检查共同证明
  `local` driver、backend 100m/5/compress 与 gateway 20m/5/compress 参数。容器日志读取使用登记容器 ID 调用带
  `--timestamps` 的 `docker logs`，在每个 OS 进程边界合并两个输出流。有限读取按登记服务逐步启动来源，
  以每路一个前瞻事件按同一 Docker Engine 的 UTC 时间全局在线归并；同一纳秒按登记服务顺序稳定消歧，
  但不能解释为跨进程因果关系。跟随读取按多个日志进程进入
  共享有界队列的到达顺序交付。
  每个事件保留独立 `docker_timestamp`，backend 可保留受控 `event_name`；backend 与 Caddy stdout
  都只是内部候选，不声明最终机器 Schema；消息不携带 Docker 前缀；
  原始单行、有限总量、读取期限、队列和事件尺寸均有明确上限。Caddy access log 只向 stdout 输出
  供控制面归一化的边缘终态候选，必须删除完整请求、响应头和用户字段，并以固定方法和路由类别替代
  原始访问细节；候选本身不声明最终机器 Schema，只有安全投影后的日志文档使用 v3。代理响应只能
  追加后端验证后返回的 Trace，直接 403/404 同时向响应和日志写入网关生成的请求 UUID。backend 投影保留脱敏后的故障字段与上下文；
  gateway access 的结构化投影须通过中央边缘事件合同校验。
- Buildx、BuildKit 和缓存策略由供应链锁与 plan 的 builder 合同共同约束；Dockerfile 不登记远程 `# syntax`
  frontend。安装不会自动执行全局或跨实例缓存清理。

性质测试通过替换合成契约观察消费者传播，不复制当前环境键、文件名、目录、路由、服务、阶段或迁移
版本清单。跨语言检查只验证投影等价性，不把被检查文件的字面值重写为测试常量。静态检查只覆盖明确
的安全或一致性事实，不以重复清单、字段存在性或路径命名形成替代定义。
