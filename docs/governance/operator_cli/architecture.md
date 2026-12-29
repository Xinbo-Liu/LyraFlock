# LyraFlock Operator CLI 架构

日常运维可以用 `lyfk` 查看中文结果。自动化脚本应从机器接口读取规范的 JSON 输出。
两者使用同一套命令定义。部署控制面负责维护实例状态和资源记录，并在中断后恢复事务。源码中的 `./lyfk instance` 会单独调用[工作台安装器](../../../scripts/install_workbench_linux.py)，使用条件见[宿主手册](../../../deploy/workbench_host/README.md)。

## 入口与职责

| 组件                                          | 职责                                                                                                     |
|-----------------------------------------------|----------------------------------------------------------------------------------------------------------|
| `lyfk`                                        | 源码按 `.python-version` 经 `uv` 定位受管 Python，标准包使用随附解释器。控制面命令以 Operator 模式启动。 |
| `deploy/deploy.py`                            | 引导脚本，建立执行上下文，输出结果并设置进程退出码。                                                     |
| `deploy/cli_contract.py`                      | 定义命令的参数、权限、执行、交互、结果身份和帮助合同。                                                   |
| `deploy/cli_catalog.py`                       | 静态表 `COMMAND_DESCRIPTIONS` 提供命令说明、处理器键、权限、参数与路由，实例入口也从这里读取绑定规则。   |
| `deploy/cli_commands.py`                      | 核对处理器表与命令声明后生成 `COMMAND_SPECS`，构造机器和人工入口的解析器与帮助。                         |
| `deploy/cli_handlers.py`                      | 每对人工路由和机器命令共用一个处理器，执行时将参数与交互请求交给对应控制模块。                           |
| `deploy/control_plane/` 与专用控制模块        | 核对实例、文件和服务的现场状态，执行事务，维护锁、比较交换（CAS）、事务日志和逆向操作。                  |
| `deploy/cli_presentation.py`                  | 分别检测标准输入、输出和错误流的 TTY 能力，处理确认交互和文本清洗，将结果文档或事件呈现给操作者。        |
| `scripts/docs/sync_operator_cli_reference.py` | 单独读取静态命令登记，生成完整的[命令参考](command-reference.md)。                                       |

普通包导入沿用调用者的模块搜索路径和字节码设置。脚本启动时关闭字节码写入，以保护 release。
解析帮助和参数只需命令登记。对于已安装入口，还需读取 release 的冻结实例身份，以确定帮助使用的命令名和绑定部署根。
构建、发布和知识库的执行模块按实际命令加载。

### 如何选择目标

三份实例声明驱动的 OCI 工作台另在实例根安装 `lyfk`。它将日常 `config` 和 `node` 操作绑定到实例根或其 `desired` 目录，调用所选发布的机器入口和应用解释器。新实例的编译、初始化以及共享节点分片核对，使用完整发布入口并显式提供目标。下表列出正式部署控制面的目标。工作台操作示例见[实例配置手册](../instance-configuration.md)。

| 使用场景                                               | 目标来源                                                                                                                                    |
|--------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------|
| 源码入口查询部署实例                                   | 使用默认命令名 `lyfk`，按命令要求传 `--profile` 或 `--deployment-root`。                                                                    |
| 已安装入口                                             | 直接运行本实例的宿主命令。入口已填入部署根，即使目录相同，再传 `--deployment-root` 或 `--bound-deployment-root` 也会返回参数错误。          |
| 本机应用的模型或插件管理、工具验证和状态查询、网络查询 | 使用 `--runtime-root`，与部署目标参数互斥。相对路径以调用目录为基准，消除点段后固定为绝对路径。符号链接和实例归属由后续文件与绑定检查核验。 |
| 源码入口仅核对软件工具定义                             | 运行 `tools validate`，省略实例目标。                                                                                                       |

实例身份由 `DEPLOYMENT_ROOT` 的规范绝对路径确定，所有入口均验证同一实例归属。安装器调用
release 自身的生成器，为实例内和宿主发布字节相同的入口，绑定部署根和精确的 Python 解释器。入口使用固定环境，
只从调用环境传入显式设置的 `DEPLOY_CONFIRMATION`，各命令仍执行自己的 TTY 检查。

已安装的普通命令解析成功后，在执行前调用 `control_plane.instance.load_release_instance_binding`，
核对冻结 Profile 的 `DEPLOYMENT_PROFILE_SCHEMA`、实例绑定和派生文件的实际字节。容器标签检查和入口安装复用该结果。
尚未物化的源码可读取模板。候选先写实例材料再写 Profile，写入期间用完整绑定确认身份。已有冻结 Profile
的 release 如有材料缺失或不一致会报错。活动查询及维护从活动 release 的冻结 Profile 取得数据、Secret 和 TLS 路径。发布计划优先采用显式 Profile，
省略时沿用活动配置。部署清单导出可以保留局部材料缺口，并在同次采集结果中说明。

部署前可用待部署 Profile 调用 `entry show`（机器命令 `entry-show`），查看配置的命令名是否已被占用。
它读取占用者的冻结材料和原安装证据，核对全部登记源码，再用原登记 Python 在限时隔离子进程内运行冻结生成器，
重建并比对入口字节。入口程序本身不参与执行。执行前后都核对管理材料，以发现采集过程中的变化。
包镜像在此核对角色、成员清单、大小和模式，归档正文由业务验收核验。机器结果提供登记身份和归属状态，
人工结果的补充信息（Human sidecar）提供现场路径。

## 数据流

`planning.py` 读取配置、源码和宿主事实生成计划。`phase_execution.py` 维护阶段顺序和脱敏失败摘要，`runtime_evidence.py` 回读运行中的容器、网络和服务。`attempts.py` 核对尝试身份，`state_store.py` 负责索引、快照和日志落盘。`diagnostics.py` 统一错误结构，终端输出由呈现层处理。

活动节点的冻结配置与引擎登记由 `configuration_engine.py` 比对。`instance_engine.py` 只核验并绑定给定的本地引擎。安装器共用的命令白名单与文件写入约束位于 `knowledge_base/install_support.py`，构建所用的依赖输入由 `scripts/assets/dependency_inputs.py` 从已核验的离线材料中选取。

```mermaid
flowchart TD
    D["COMMAND_DESCRIPTIONS"] --> C["核对处理器键，绑定 COMMAND_SPECS"]
    D --> R["命令参考和实例入口"]
    B["HANDLERS"] --> C
    C --> O["Operator 参数解析"]
    C --> M["machine 参数解析"]
    O --> E["执行政策核验与 CliExecutionContext"]
    M --> E
    E --> H["登记 handler"]
    H --> V["文档或事件流的合同身份核验"]
    V --> J["machine：canonical JSON stdout"]
    V --> P["Operator：Human Presenter stdout"]
```

`lyfk` 与已安装的实例命令以 `--operator` 进入 Operator 解析器。执行上下文提供有界 runner 和
交互端口；预览、提示、进度及错误写入 stderr，最终文档和事件流写入 stdout。

Operator parser 只改变路由层级、参数投影和最终展示。权限校验、外部命令预算、handler、结果合同和退出政策
都直接来自同一登记项。`lyfk release plan` 固定 `mode=candidate`，要求显式 `--profile` 与
`--source-root`，只生成计划，不授予候选或正式部署权限。

## 命令合同

`DeploymentCommandSpec` 对一条命令完整登记：

- `name`：canonical flat 命令名。
- `effect`：副作用类别由 [`DeploymentCommandEffect`](../../../deploy/cli_contract.py) 定义，覆盖只读、准备、文件写入与部署事务。
- `arguments`：当前实际使用的 argparse 子集，以及 Operator 的 `VISIBLE/FIXED` 投影。
- `handler`：machine 与 Operator 共用的唯一处理器。
- `execution`：`NONE/LINUX_ROOT/DEPLOYED_LINUX_ROOT` 权限与 `QUERY/EXTENDED` 外部命令预算。
- `interaction`：TTY、提示和必须先展示的预览合同。
- `output`：document/stream、允许合同闭集和退出政策。
- `help`：summary、description、category 和分类调用示例；每条示例明确声明可直接执行，或标出必须替换
  的现场值及其来源。
- `confirmation_prefix`：有确认要求时的稳定前缀；最终 token 构造和校验仍由业务处理边界负责。
- `operator_path`：可选 Human 嵌套路由。

`CliArgumentSpec` 只覆盖 positional、optional、`Path/int/str`、choices、`store_true`、required/default 及
Operator 投影。命令参考生成与合同测试校验静态 catalog 的名称、路由、参数目标、输出闭集、帮助和
确认前缀。运行入口直接投影已登记命令，参数注册仍校验其合同；用户参数、执行权限、交互确认和
结果身份分别由解析与执行边界核验。

## 执行与结果

`CliExecutionContext` 提供 `interaction`，并在 handler 首次取得 `runner` 时核验宿主运行策略、创建执行器；
同一命令的全部阶段复用该执行器。软件目录的列举、描述和比较只读取目录文件，不要求部署运行策略。
本地工具验证和状态查询使用当前项目解释器执行有界子进程，同样不读取部署宿主运行策略。
候选、首次安装及宿主维护在调用变更函数前取得执行器，策略失败不会进入事务；Profile 导入由自身读取
边界核验策略。本地应用插件管理使用自己的配置、CAS 与控制端点，不使用部署宿主命令环境。
插件启停和刷新只在纯 `--runtime-root` 目标下交给原本机属主边界；部署目标或安装入口仍要求 Linux root。
本机控制端点继续只支持 Linux，核验私有目录、配置绑定、socket 属主和内核对端 UID。
`ExecutionPolicy` 的 query 与
extended 类别分别读取中央查询和事务的单条外部命令默认预算，精确秒数由生成的命令参考展示；
状态采集的总预算进一步限制剩余执行时间，镜像构建等阶段使用 Control Plane 的专用预算。

handler 必须显式返回：

- `CliDocumentResult(contract_id, document, human_context=None)`；或
- `CliStreamResult(event_contract_id, events, display_timezone, color_mode)`。

executor 只按声明身份校验一次：返回身份必须属于该命令 `OutputContract` 的允许闭集，文档或每个事件的
`schema` 必须与声明身份一致。它不会遍历 validator 猜测结果类型。canonical parser 不接受全局
`--format`；最终结果文档和 stream event 始终写 canonical JSON stdout，文档的分级退出码不改变结果通道。
`human_context` 只承载 handler 或
失败关闭边界已从同一次检查得到、且只允许 Human Presenter 展示的定位或解释事实，不进入 canonical
JSON，也不扩大机器 Schema。稳定错误文档的 `issues` 条目仅包含 `code/key/reason/remediation`；
真实文件、目录、可执行文件的位置及已确认的完整容器身份仅经错误 sidecar 交给人工视图。机器可读的 `reason` 保留稳定原因。

退出政策只有三种：普通成功、读取文档 `exit_code`、或在证据收集为 partial 时返回 1。日志流被
`KeyboardInterrupt` 中断返回 130；下游正常关闭日志流时返回 0，已形成文档的 stdout 断管仍保留文档退出码。
稳定控制错误返回结构化诊断；诊断 stderr 断管保留原失败退出码，未归类内部错误保持独立失败语义。

仅实际写入或刷新标准流时的断管按上述退出政策处理，并静音对应通道，避免解释器再次刷新导致退出码 120。
处理函数、事件数据源或格式化失败保留失败分类；关闭事件数据源时，清理失败不会覆盖正在传播的原始异常。
Operator 和 storage 参数错误只显示登记参数、允许选项及安全诊断，不回显任意输入值或控制字符。

完整 `status` 返回 `lyraflockDeploymentStatus/v4`；`status --quick` 返回独立的 `lyraflockDeploymentQuickStatus/v2`，仅采集本实例活动
归属、登记身份、backend 运行与健康、gateway 运行、systemd 和活动存储绑定。快速模式不启动临时容器，
未采集的证书、备份、磁盘、安装材料、共享网络、ACL 和 BuildKit 检查会在结果中列出。
两种输出的存储 `schemas` 均保留各登记域的版本、DDL 指纹与目录摘要。`storage schema-status` 比较的发布版本
限于 release 声明的认证和会话两域；登记摘要不代替现场目录核验，也不授予发布资格。

快速与完整采集分别使用 5 秒和 60 秒总预算，在组件边界检查截止时间，外部命令消费剩余时间；
本地同步读取不被抢占，预算不是整个 CLI 进程的强制终止时限。未完成检查显示 `unknown` 或 `not_collected`，
不判为健康。两种 status 成功返回文档时退出码均为 0；`doctor` 负责分级退出，支持包复用同次完整状态结果。

完整与快速状态共用 unit 判定及活动存储与 release 的绑定核验。日志配置从同次完整 inspect 投影。
只读命令缓存按完整参数及错误检查策略区分结果，允许非零返回与要求成功的调用分别复用。
查询只在请求内复用容器、策略、登记索引等快照。历史逐条校验 plan 内容摘要、plan/run Schema、身份和时间，
返回前复核索引未漂移，全量索引读取不超过两次。`history --limit` 指定最多返回条数，Human 完整展示返回
结果；保留历史计算复用同一索引快照机制。status 与 history 在采集前后还会核对独立于索引的活动指针。
查询期间目标切换或索引漂移时返回稳定诊断，由操作者重新查询；查询不使用跨请求缓存或覆盖全程的部署锁。

## 网络配置查询

人工入口 `network show` 与机器入口 `network-show` 共用 `lyraflockNetworkStatus/v1` 结果和处理器。实例选择使用安装绑定、
`--profile`、`--deployment-root`，或与部署目标互斥的 `--runtime-root`；不自动寻找实例。
`deploy/network_control.py` 只编排请求内采集、来源关联及差异，`network_dependencies.py` 调用受管
数据库、知识库和备份绑定读取器。`network_presentation.py` 是无 I/O 的完整人工视图。

已登记 backend 中的 `scripts.operations.runtime.network_show` 使用一次 Settings 来源快照及
`app.composition.network` 投影，沿现有 provider 注册表调用纯解析函数；它不装配应用、创建连接池、打开
插件或读取模型凭据。PostgreSQL 私密配置由绑定解析器读取，只有公开连接字段进入结果。插件状态由
Linux 私有控制通道读取。部署声明的摘要保留在 `values.deployment_revision`；运行状态中的期望与活动修订
保留在 `evidence`，只在资源就绪、无待处理转换且两者一致时标记 `runtime_revision_matches`，不把部署
摘要与包含实例策略的运行修订直接比较。网关参数来自所选实例网关容器的 `caddy adapt` JSON；未输出的 Caddy
默认项不由 Python 猜测。公开证书由应用运行环境解析，私钥只定位；辅助入口不可用时摘要保持未知。

插件网络投影使用独立的可选中立端口；实现负责把自身编译错误转换为投影合同的 `ValueError`，查询层不
认识 MCP 等实现的异常类型。宿主与辅助入口共享未知组件族定义；字段白名单保留在组件所有者，不能自动
遍历全部配置。网关命令、adapter 和容器配置路径消费中央部署合同。进程返回的版本化投影在边界核验一次
结构，损坏结果按能力不可用降级，不进入来源关联或展示；查询结果不参与部署预检或业务运行准入。

结果中 `sources` 标注默认、显式环境、Profile、部署派生或投影来源；字段名和环境变量名可供定位，完整
文件路径通过同次查询的 `human_context.locations` 展示。`values` 是配置事实，`verification/evidence`
分别给出创建环境核对、容器身份、插件修订或未核对原因。创建参数一致不证明进程已重新加载配置，
网关 `adapted_file_only` 也不证明进程内存一致。主目标只表示路由配置，入站来源、出站白名单和容器网段
分开呈现。工具不推断公网出口或 NAT，分别标记停用、未配置、非法、未知和不适用。

实际来源与 `registered_source` 分开保留：中央部署别名、Secret 的 `_FILE` 输入、登记文件和实际挂载均可
定位。缺少创建环境键或挂载换绑会标记差异；容器环境中无法证明供值方式的键不推断为 Compose 来源。
网关公开证书优先取正式 adapt 引用的实际挂载，并保留与登记文件的差异；只有登记材料时明确标注
`registered_file_only`。反向代理超时同时保留非秘密的路由匹配条件。未登记 HTTPS 开关时显示未知，
继续保留可解析目标；组件失败或预算耗尽保留该组件的未知条目，插件未登记与控制通道不可用分别呈现。

查询复用快速状态的 5 秒预算及有界执行器；容器 inspect、配置快照和公开证书只在本次请求内复用。
Linux 容器辅助入口共享宿主 monotonic 截止时间，并预留结果返回时间；同步文件读取不被抢占。
本地运行根沿本地工具查询使用当前项目解释器的有界子进程，调用同一辅助入口；应用依赖不加载到宿主
CLI，导入与配置采集共用预算。不自动选择另一解释器；缺少应用依赖返回未知，不存在的运行根明确失败。
返回前复核活动 release，插件配置变化只降级对应插件。辅助入口缺失、停机、权限不足或预算耗尽保留已取得事实，
成功形成文档时退出 0；实例冲突、多个容器匹配、身份不一致及命令错误仍失败。查询不执行 DNS、TCP、TLS 握手或业务请求，
不启动临时容器、不安装或升级组件，不构成部署门禁或连通性验收。

## 交互与通道

stdin、stderr 和 stdout 的 TTY 能力分别采集，不能用一个通道替代另一个通道的能力判断。命令声明
`tty_required` 时，统一执行边界在加载运行策略和调用 handler 前同时要求 stdin 与 stderr 为 TTY；handler
不承担按命令名分派的终端检查。

| 内容                               | 通道           | 约束                                                                |
|------------------------------------|----------------|---------------------------------------------------------------------|
| 最终结果文档                       | stdout         | machine 为 canonical JSON；Operator 为明确 Human 视图               |
| stream event                       | stdout         | machine 每行 canonical JSON；Operator 按事件合同选择登记 Presenter  |
| preview / readiness / verification | stderr         | 必须在可能的确认或生产 mutation 前成功展示                          |
| prompt                             | stderr + stdin | 提示写 stderr，以 `stdin.readline()` 读取，不污染 stdout            |
| progress                           | stderr         | 只在适用 TTY 上尽力显示；通道中断不得终止外部事务，也不进入机器输出 |
| error                              | stderr         | machine 保持稳定诊断；Operator 可另列有界的真实定位位置             |

Operator 只检查所选命令。读取事件流前核对事件展示器，执行写操作前核对结果展示器，声明了预览的命令也核对预览展示器。
只读文档按实际返回的合同呈现，显式选择结构化输出时使用 canonical JSON。运行时交互端口核对预览合同、提示权限与确认前缀。校验失败时中止后续确认或变更，已经形成
的 candidate/journal 事实保持原样并由同一命令恢复。精确确认 token 的最终构造与校验由 handler/Control
Plane 持有，交互端口只负责取得操作者输入。非交互自动化必须使用 canonical machine command 和显式
确认输入，不向 `lyfk deploy` 注入隐式交互替代品。

## Human Presenter 安全边界

Human Presenter 按文档、事件或稳定诊断的合同选择展示字段。它只读取对应合同已经验证的
公开白名单字段，并执行以下通用边界：

- 普通标量执行控制字符清洗、单行规范化和长度限制，集合限制展示数量；
- 可复制命令按已绑定参数完整编码，保留参数中的空白和引号，不参与普通提示的入口名替换；
  非法参数、无法安全显示的字符或超长命令形成展示错误；
- 如果没有为返回结果定义展示规则，程序会提示无法安全显示，不会直接把 JSON 排版后输出。已有展示规则时，各 Presenter 只显示
  明确允许的字段。普通标量字段缺失或格式不符时，用长度受限的“未知/不可展示”代替，不列出无法识别的键。
- 不读取文件、环境、Docker、网络、内部 journal 或其他运行资源；
- 错误定位只展示控制边界已确认与失败直接相关的路径并去重、限量；不解析异常正文补猜位置，不展示原始
  PATH/env、文件正文、未经解析的符号链接文本、argv 或外部命令输出；
- 不根据字段名称推断 health、readiness 或业务可用性；`status` handler 使用同一快照生成 doctor checks，
  再按 `(component, code)` 形成 Human-only 运行态说明，明确区分“证据不可得”和“已验证不合规”；活动
  发布运维告警的来源、含义与安全处置来自 `OperationalWarningCode` 类型定义，其中发布记录持久告警与
status 现场派生告警明确区分。Presenter 只展示已登记的告警，
  不按原因码字符串猜测，也不改变 canonical status/doctor 文档；
- stream 由事件合同选择唯一 Presenter；logs Presenter 复用现有单行 formatter、严重性颜色和项目固定
  上海显示时区，`main()` 不读取 logs 专属参数。

preview/交互失败返回 `HUMAN_INTERACTION_FAILED` 并阻断其后步骤；它不把已有 candidate 或 journal
伪报为零副作用，也不撤销已完成的步骤。handler 返回后的结果合同、Presenter 或非断管输出故障返回安全的
`RESULT_EMISSION_FAILED`；正常断管遵循上述退出政策。这些输出故障均不重新调用 handler、不触发清理，
也不修改 journal；Human 与 canonical machine 输出采用同一政策。

## 协议身份

| 合同                                   | Schema 定义位置                                                                                                                                                                 |
|----------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Release Identity                       | [`python_runtime.py`](../../../src/agent_contracts/deployment/python_runtime.py) 的 `RELEASE_IDENTITY_SCHEMA`；发布值见 [`release/current.json`](../../../release/current.json) |
| Edge Runtime Policy                    | [`edge_security/runtime.py`](../../../scripts/operations/edge_security/runtime.py) 的 `EDGE_RUNTIME_POLICY_SCHEMA`                                                              |
| Runtime Topology                       | [`runtime_topology.py`](../../../src/agent_contracts/runtime_topology.py) 的 `RUNTIME_TOPOLOGY_SCHEMA`                                                                          |
| Deployment Profile                     | [`configuration.py`](../../../src/agent_contracts/deployment/configuration.py) 的 `DEPLOYMENT_PROFILE_SCHEMA`                                                                   |
| Deployment Plan / Run                  | [`control_plane/contracts.py`](../../../deploy/control_plane/contracts.py) 的 `SUPPORTED_PLAN_SCHEMAS` / `RUN_SCHEMA`；计划按源码或标准包输入选择                               |
| Deployment Index                       | [`control_plane/state_store.py`](../../../deploy/control_plane/state_store.py) 的 `INDEX_SCHEMA`                                                                                |
| Operator Status / Quick Status / Entry | [`control_plane/contracts.py`](../../../deploy/control_plane/contracts.py) 的 `STATUS_SCHEMA` / `QUICK_STATUS_SCHEMA` / `ENTRY_SCHEMA`                                          |

版本后缀是合同身份的一部分，实际值由上述定义维护；各命令允许的输出身份由
[命令参考](command-reference.md)从命令登记自动生成。安装与运行材料须通过相应解析器，
不能把不受支持的 Profile 或运行策略转换后继续执行。

查询和安装恢复均核对计划与运行记录的内容摘要、规范路径、索引身份和当前事务状态。
安装器校验本次安装的解释器、策略、入口模板和运行材料。缺少登记、格式不受支持或身份不符时立即停止。
[发布身份定义](../../../release/current.json)登记 `release_version`、模块版本和工具链版本。

## 事务不变量

- CLI 遵守控制面的锁、CAS、事务记录、续作、失败清理和备份摘要确认规则。
- preview 不是授权；只有精确确认与 mutation 前持锁漂移复核共同允许前向动作。
- Operator route 不解析未登记活动 release，不接管未登记运行对象，不扫描名称前缀。
- 只有同一计划的未完成事务可以续作。已启用的实例不得重新初始化。
- 输出展示失败不能改变已提交事务；执行失败也不能伪装为展示问题。
- 命令参考和实例入口只读取静态命令表。解析器使用同一组声明绑定处理器。

## 同步边界

- `bind_commands` 要求处理器键与声明逐项匹配。缺少登记、多出入口或处理器不可调用时均拒绝构造解析器。
- `cli_contract.py` 拥有合同类型与静态闭包；`cli_presentation.py` 拥有交互和展示；本文只解释两者共同
  形成的公开边界。
- `uv run python -B -m scripts.docs.sync_operator_cli_reference --write` 物化命令参考；同一入口的 `--check` 比较
  生成结果。手写导航和链接检查只负责定位已有文档，不复制命令合同。
- `deploy/OPERATIONS.md` 拥有操作流程，`deploy/GOVERNANCE.md` 拥有状态机和事实归属。
