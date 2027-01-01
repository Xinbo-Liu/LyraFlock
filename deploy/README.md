# 部署与运行

如果管理员已经为你开通账号，可直接登录工作台[使用智能体](../docs/getting_started.md)。自行部署时，请先选择安装方式。

- **Linux amd64 容器版**　已备好 Docker Engine 和 Compose 时，按[在线一键安装](standalone/README.md#在线一键安装)从正式发行页复制命令。持有离线包或已核验附件时，按[手动与离线步骤](standalone/README.md#手动下载与离线安装)安装。两条路径共用同一套数据库和账号初始化流程。
- **Linux amd64 原生版**　已取得内含 Python 和 PostgreSQL 的原生单机包时，按[原生单机指南](quickstart.md)使用包内的 `lyfk` 安装。
- **受管部署**　需要管理团队成员、发布组织共用的智能体或启用团队知识库时，请部署[受管工作台](workbench_host/README.md#安装与日常使用)。

各安装方式的命令、数据和备份不可混用。下文的命令适用于受管部署。工作台、管理页面和 `/business-workbench-api/v1` 共用一个 `public_origin`，并使用同一套独立的账号体系。

| 你准备做什么             | 从这里开始                                                                                                                                                                                                   |
|--------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 用完整源码首次安装工作台 | 在源码根使用 `./lyfk instance`。先看[安装条件和首位管理员](workbench_host/README.md#安装与日常使用)。                                                                                                        |
| 接收标准容器包           | 先[核对索引和归档](OPERATIONS.md#标准包接收与解包)，再使用包内 `./lyfk` 及[命令参考](../docs/governance/operator_cli/command-reference.md)。包内入口使用随附管理解释器，未提供源码专用的 `instance` 子命令。 |
| 管理已登记的项目         | 从[节点与服务归属](#节点与服务归属)确认目标，使用绑定到该实例的命令。                                                                                                                                        |
| 恢复数据                 | 先[排空并备份](OPERATIONS.md#备份范围)，在[同版本空目标](OPERATIONS.md#全新安装与同版本恢复)检查数据、文件和权限。                                                                                           |

## 安装前核对

1. 选择唯一的实例标识、存储代次、HTTPS 地址与目录。核实主机、端口、进程、数据库和索引的归属。
   确保证书覆盖用户实际访问的站点地址。再按照[客户端验证指南](edge_security/CLIENT_TLS.md)检查 TLS 连接，并确认能打开登录页。
2. 准备版本匹配的后端 wheel、前端构建产物和运行依赖。如果启用知识库，还要准备知识服务所需的文件。离线安装时，需提前备好 Python 依赖、可信镜像和解析资源。
   准备全新的应用存储。启用知识库时另备独立知识空间。恢复演练见[同版本备份与恢复](OPERATIONS.md#全新安装与同版本恢复)。
3. 按[实例配置手册](../docs/governance/instance-configuration.md)配置模型及存储。模型服务按任务能力配置，
   每个凭据放在对应实例的私有槽位。MCP 使用[工具准入与运行说明](../docs/plugins/mcp-operations.md)。
4. 从源码根目录执行 `./lyfk instance --help`，按安装指南完成静态预检、安装、首位管理员引导和启动。
   从获准浏览器访问根地址登录，再核对角色、模型状态和一次真实任务。

[Compose 基础模板](docker-compose.yml)和[网关路由](Caddyfile)由部署控制面消费。
它们需要对应实例的配置、挂载、网络及角色服务，不支持直接在源码根目录运行 `docker compose up` 完成首装。
受管节点命令只对已登记的项目生效。宿主安装、受管容器和验证工具不得混用目录、运行身份和端口。

控制面只操作计划、运行记录、索引、活动指针及运行策略登记的对象。每个实例使用独立的
`DEPLOYMENT_ROOT`、`AI_INSTANCE_ROOT`、凭据根、证书根和网络。使用 `DEPLOY_COMMAND_NAME` 定制已安装的控制入口时，
核对同机实例保护清单和命令冲突。

### 核对系统依赖

[系统包锁](system-packages.lock.json)登记构建时使用的发行版、下载位置、文件大小及 SHA-256。
Alpine 输入按发行分支和架构核验。Debian 主仓、更新仓和安全仓须属于同一发行版和同一取件时点。
安装器先验证 InRelease 签名，再核对正文中的发行代号、发布日期、有效期和压缩索引摘要。
固定快照以 URL 中的 UTC 归档时刻核验，实时镜像以安装时刻核验。更新仓和安全仓必须声明有效期。
安装时不联网补包，来源或摘要不一致即停止。

冻结的输入只能复现锁定时点的系统版本。发布新构建前应重新检查安全更新，成套刷新签名索引及其引用的包，
并在同一基础镜像中断网验证依赖、解释器和原生扩展。

## 节点与服务归属

业务节点在实例根运行 `./lyfk node status`。控制器读取 `active.json`，按登记的 SSH 主机公钥指纹或 Linux machine-id 选取本机的冻结分片，逐个核对角色、镜像、运行状态和健康状态。同一角色有唯一归属，一个容器可以承载多个角色。工作台 Web 可以同时承载模型网关、OCR 作业和插件管理。GPU 推理服务有独立的发布周期。

托管项目由 `instance.json` 和 `models.json` 中的归属声明生成，Compose 文件按摘要固定。`node apply` 使用本机已有镜像更新登记的项目，`node remove` 只移除本节点的托管项目。两项变更均使用实例绑定的部署锁，初始化后可用 `node status` 核对现状。共享推理服务和委托给数据安装器的服务按登记的容器名与镜像核对，保留原有生命周期。

含公开 TCP 映射的托管服务共用 `node_transport.py` 的安装与回收路径。安装器按实际网桥的完整 ID、
归属标签和 IPv4 子网登记保护，不修改已冻结的 Compose 原文。公开容器关闭 Docker 自启动，
由实例 systemd 单元在 MSS 规则复核后接管；普通单元停止时保留规则，显式移除才回收。
systemd 登记指向 `/var/lib/lyraflock-compose-transport/<单元组>/` 中按内容摘要冻结的绑定与执行程序。
实例的 `generations/<摘要>/` 只保存该次发布的清单文件，同代可逐项复核和重发。
`node status` 同时核对登记材料、单元、容器与规则。重建中断后沿原实例命令续作；
网桥仍有运行消费者、停止无法证实或资源身份冲突时，保留登记和保护供核查。

推理节点可以用机器命令 `node-status --plan "$node_plan"` 核对单份冻结分片。需要为业务节点的发布提供回执时，使用[实例配置手册](../docs/governance/instance-configuration.md)中的只读采样命令。模型和 OCR 的用途绑定保存在 `models.json`；运行时从生成的插件文档和分配的凭据文件加载配置。

OCR 节点登记记录服务与模型身份。实例的模型策略决定可选模型和参数，工作台按当前账号及原授权分区核验
每笔操作。受保护的服务另从本实例分配的凭据槽位取得认证头。可以先登记模型，随后独立授予服务访问权。
管理页面分别显示实例尚无凭据、服务拒绝凭据和引擎未就绪。刷新插件会重新探测模型，已就绪模型在每次
请求时重新读取凭据文件。凭据轮换或撤销后，下一次请求直接使用当时的授权状态。

知识库所在的应用节点持有原件、解析作业、索引和访问授权。它通过 `prepare_scan_project` 在既有
知识实例目录准备原件和规范正文扫描服务，并将它们登记在本节点。知识实例首次登记由数据安装入口完成；
准备扫描时以 `instance.json` 核对实例和运行代次。远端模型端点按请求接收推理所需输入。每次扫描从阶段
套接字取得实际进程和容器身份，再核对镜像、阶段配置与签名库。解析与扫描镜像按已核验的平台清单摘要匹配本机副本，离线构建回执保留原来的下载位置。

工作台 OCI 项目的 `operations` 服务在应用节点监听实例内的操作套接字。导入和索引构建按原操作号持锁，
队列按任务类型持锁。生成服务时通过 `executor_client` 指定应用节点上由 root 管理的 Docker 客户端。
发布器在工作台镜像内执行客户端版本检查，通过后将它只读挂给执行器。执行器使用宿主 PID 和 cgroup
命名空间核对容器与任务身份，与 Web 共用网络。维护中若单独停启 Web，也须重启执行器以接入新网络。
接收端核实实例、容器和制品，通过账号服务重读原操作权限，再运行知识库控制命令。
Qdrant 的领取、独立观察、写凭据撤销及构建后的清理使用知识库已有的后台执行器。节点启动时为控制
容器和一次性任务准备同一个宿主可见的私有 tmpfs，卸载时只回收本实例拥有且已结清的挂载。
控制容器在同一挂载内将暂存正文原子发布到规范目录，其他数据服务目录以只读方式挂载。
清理轮次按持久唤醒记录接回原构建。接续时只核对该操作的父工作器，父工作器收尾后才领取本地清理。
容器引擎由这个部署服务管理。每份资料的父容器只挂载已登记的导入包和所属空间，
解析器使用独立的无网络容器，扫描、提交与工作台原文读取共用同一份内容摘要。
进程退出记录保存在实例的 `operation-receipts` 目录，业务终态由知识控制库提供。

应用节点的 `diagnostics` 服务按实例、运行代次与已登记的 Compose 服务读取本机容器状态和日志。
只有采集进程接触容器引擎。查询进程降权后通过实例套接字提供运行概况、筛选与导出，
使用只读的脱敏事件索引。索引在内存中最多保留七天、16,000 条、24 MiB 事件内容；
重启后从容器仍保有的日志重建。页面显示实际可查区间和缺失来源。安装记录和数据卷容量单独读取。

资料唤醒和领取读取知识实例的 `storage-capacity.json`。独立数据部署将
`colocated_embedding_gpu` 设为 `null`，导入只观测本地持久卷的可用字节和 inode。
同机单卡安装由嵌入服务的部署记录登记共享设备及阈值，沿用对应的显存余量检查。

处理中心显示“等待资料执行节点”时，导入已经受理，本次派发尚未建立连接。队列沿用原操作，
接收端恢复后自动唤醒。已发出请求后丢失响应时，按原操作回执核对执行状态。

KB 安装记录只执行 schema `3` 的 `network_plan`；核心数据、嵌入、应用三网使用独立私有 `/24`，
安装预检拒绝与其他 Docker 网络或宿主路由的网段冲突；本实例桥设备的归属和网段均核验后，
仅复用对应的 kernel 直连、local 和 broadcast 路由。查询绑定也使用 schema `3`，初始化 HBA 由同一安装计划生成。
备份 SFTP 绑定使用 schema `2`，单独登记备份网并匹配所属实例计划；不接管旧安装或共用旧可写数据。

## 稳定入口

- `lyfk`：从受信源码调用的人工运维入口；实例查询须显式选择目标。
- 标准包 `lyfk`：使用包内管理解释器调用同一 CLI；`--package` 选择固定描述与预制镜像输入，
  `package prepare` 保存自定义安装根下的稳定管理材料。容器包由 `deploy --preparation` 按原意图续作，
  管理包的回执提供同一准备记录的清单导出命令。
- 宿主 `lyfk`：edge install 后发布的稳定入口，绑定目标 release 的精确 Python 和同一
  `deploy/deploy.py --operator`，并固定绑定自身部署根；可通过 Profile 显式定制名称。
- `deploy/deploy.py`：自动化使用的规范 JSON 接口。最终结果文档和流事件写 stdout；不接受
  全局 `--format`。

在已安装的实例上，从任意目录运行以下查询。示例使用默认命令名 `lyfk`；命令名经过定制的实例使用自己的入口：

```bash
lyfk status
lyfk status --quick
lyfk entry show
lyfk doctor
lyfk history
lyfk deployment-export
```

`status`、`doctor`、`history` 等查询使用本实例登记的 Profile。完整 `status` 会显示
实际解析的 Profile、活动 `plan_id` 和计划文件路径，`history` 会显示每条登记记录的计划身份与路径。
运行态检查和活动发布运维告警同时给出稳定码、事实来源、实际含义与安全处置，
并区分“证据不可得”和“已验证不合规”。

源码入口查询部署实例时，须显式提供该命令支持的 `--profile` 或 `--deployment-root`，不会从当前目录或
宿主单例指针推断实例。已安装的宿主命令自动带入部署根，调用时省略 `--deployment-root`，重复指定同一路径也会被拒绝。
源码 `tools validate` 未选目标时只验证软件定义；模型和插件管理、工具验证和状态查询、
网络查询通过 `--runtime-root` 显式选择本机应用，不能与部署实例参数并用。相对路径以调用时的工作目录为基准。
使用源码首次安装时尚无活动 release，须显式给出 Profile。以下命令中的 Profile 路径和当前工作目录
分别是操作者需要确认的现场输入：

```bash
read -r -p '首次安装 Profile 绝对路径：' PROFILE_PATH
SOURCE_ROOT="$(pwd -P)"
./lyfk deploy --profile "$PROFILE_PATH" --source-root "$SOURCE_ROOT"
```

如需在部署前单独进行只读预审，可运行：

```bash
./lyfk release plan --profile "$PROFILE_PATH" --source-root "$SOURCE_ROOT"
```

`deploy` 会自行计算并展示实际使用的计划；单独预审是可选步骤。
标准包的核验、输入选择与相同部署流程见[发布流程](OPERATIONS.md#发布流程)。源码计划和包计划分别
保留其输入身份。候选、首次启用和中断恢复由同一控制面负责。
标准容器包支持 Linux/amd64，不要求目标机具备 Git 检出或全局 Python/uv。缺资源时仍可保存准备材料并
导出静态清单；回执给出稳定位置和续作命令。管理材料准备、资源齐备和业务部署成功分别表达。

完整 route、参数、权限、副作用和分类调用示例见
[Operator CLI 命令参考](../docs/governance/operator_cli/command-reference.md)。

## 应用 PostgreSQL 首次安装

每个正式或候选实例使用独立 PostgreSQL 集群，固定 2 CPU、4 GiB 内存和锁定 digest 的离线镜像。
首次安装消费者读取应用数据根 `.local_control/application-postgres-install.json` 的 root 私密请求，
核对冻结实例与代次、空 PGDATA 的设备和 inode、私网监听地址、宿主 Python、代码根及所有输出路径。
备份可显式关闭；启用时还需核对复制客户端 CIDR 与异机目的登记。
资源发生碰撞或初始化中断时保留材料供对账，不覆盖既有对象。

安装器按会话与任务、账号、上传和 OCR 分配运行角色，另行分配迁移、维护、只读和备份职责。
Web 服务只挂载运行时需要的凭据，管理员、迁移、维护和备份凭据由宿主单独管理。
备份启用时，复制 HBA 仅对登记的备份角色和私网来源开放 SCRAM；关闭时不登记备份目的或开放复制连接。
HBA 原始文件摘要登记到资源清单，容量采样、维护与存储发布不受备份开关影响。
备份配置见[PostgreSQL 实例管理](../docs/governance/postgres_operations.md)。
`application-postgres.json` 是后续控制面的唯一绑定入口。

迁移入口安装结构并登记角色权限，再由 generation 的显式 prepare/promote 流程发布。
发布前先执行一次固定 PGDATA 采样并启用同实例 30 秒 timer；运行时采样缺失或超过 60 秒即拒绝新受理。
外部治理账本与物理清退职责保持独立，容量采样和数据库行已删除均不代表物理清退完成。

## 文档导航

- [部署与运维手册](OPERATIONS.md)：Profile、首次安装、日志、证据、备份、支持包和 break-glass 流程。
- [部署控制面架构契约](GOVERNANCE.md)：事实归属、状态机、锁、CAS、journal、inverse 和失败边界。
- [Operator CLI 架构](../docs/governance/operator_cli/architecture.md)：唯一命令 catalog、两类入口的字段转换、交互、
  输出通道和终端结果展示。
- [运行配置参考](../docs/governance/configuration_reference.md)：Settings、Profile、Secret/TLS 与生成的 Compose 配置。
- [边缘安全说明](edge_security/README.md)：Caddy、ACL、systemd 和离线 PKI。
- [存储 generation 操作](../docs/governance/storage_generation_operations.md)：PostgreSQL 代次、备份与恢复。
- [凭据轮换手册](../docs/governance/credential_rotation.md)：证书与凭据的独立维护边界。

## 职责边界

命令合同只由 `COMMAND_SPECS` 定义，部署事务与运行事实以 `GOVERNANCE.md` 所列控制面类型和状态为
准，操作流程由 `OPERATIONS.md` 解释，终端显示字段由 Operator CLI 文档域解释。

`deploy.control_plane` 按职责组织部署实现；调用方直接导入下列所属模块的公开函数和类型。
包入口不转发符号或加载执行链，帮助及参数校验不提前启动构建和发布依赖：

- `contracts.py`：数据合同、状态枚举、异常和 runner/protocol。
- `local_io.py`：有界命令、稳定 JSON、文件锁和原子写入原语。
- `state_store.py`：plan、run、index、发布快照及恢复状态的持久化边界。
- `instance.py`：Profile、策略和拓扑的纯实例投影及冻结材料校验。
- `planning.py`：从 Profile、源码工作树或标准包及按需取得的宿主事实形成不可变计划。
- `preparation.py`：在最终实例布局中保存标准包、冻结 Profile 和准备状态，保留缺件续作位置。
- `management_runtime.py` 负责核验本次安装的管理解释器及其支持的格式。
- `build.py`：BuildKit、镜像、实例卷布局和配置预检。
- `storage.py`：应用 PostgreSQL 绑定、宿主存储命令、候选代次准备和备份容量核验。
- `candidate.py`：候选构建、验收、终止、证据与精确清理事务。
- [阶段记录](control_plane/phase_journal.py)核对候选与正式阶段的完成顺序、唯一在途后继和证据。正式回滚先处理在途阶段，再逆序撤回已完成阶段。尝试过的阶段时限保留，候选重验或取消不能把回滚后的空完成列表当作从未发布。
- [首装执行](control_plane/promotion.py)负责首次启用、正式验收、观察和未完成安装的恢复。提交点前按原记录清理，提交点后按原计划向前修复，避免撤下可能已经接收流量的服务。

源码构建时，candidate 先核对宿主与专用 BuildKit 容器各自选中的 IPv4 默认出口。容器有效出口 MTU 高于宿主上限时，只有容器出口未单设路由 MTU 且目标 MTU 至少为 1280 时，才降低该容器的出口接口 MTU。仅当 `buildkit0` 的 MTU 大于容器有效出口时才需要一条首位 TCPMSS 规则。status、doctor 和 readiness 只读检查。核验条件与故障处置见[部署运维](OPERATIONS.md#源码构建补充条件)。

`application_postgres_installation.py` 负责安装输入读取与待创建绑定的投影，只依赖标准库及仓库合同。
候选清理和数据库首装共用该解析入口；数据库驱动、连接和写入由首装执行器加载，控制面宿主无需安装驱动。

`instance_entry.py` 生成固定绑定的双入口，只将显式 `DEPLOY_CONFIRMATION` 透传到固定环境。入口归属由
冻结计划、安装证据、活动指针和完整源码共同证明。本次登记的生成器在有界隔离子进程内重建入口并逐字节核验。
不执行占用程序，不维护全局注册表，不覆盖或回收已有命令。

宿主安装制品的静态导入计划按模块名、归档路径和完整源码最多复用 512 份不可变结果，避免同一候选的
多个制品反复解析源码。每次构建仍通过当前读取器取得全部成员，检查当前包布局与依赖闭包，并实际
编译和装配归档；源码、包归属或路径变化会重新解析，不缓存文件身份、依赖存在性或安装权限结论。

操作者与自动化通过稳定 CLI 调用所属模块，命令、状态机和运维流程各有唯一实现。

插件配置采用 `lyraflockDeploymentProfile/v4` 必填键 `PLUGIN_CONFIGURATION_HOST_FILE`，文件名固定
`plugins.json`。控制器唯一派生同目录并只读挂载至 `/run/plugin-config`；同目录 `secrets/`
支持原子凭证替换。目录必须由 root 管理且允许运行身份读取，例如 `root:root 0755`；
配置及凭证文件使用 backend 身份 `10001:10001`、`0400` 或 `0600`。部署声明由维护命令持锁
原子切换；`plugins configure` 向 PostgreSQL 追加实例策略修订，再由插件管理器应用资源配置。
容器内无权改写部署目录。配置目录不能嵌套于发布、应用状态、Secret 或 TLS 根。
控制 socket 保存在已登记的应用状态卷 `.local_state/plugins`，无需公网管理端口。
MCP 新实例登记使用已登记的 migrator 和维护排他锁；
预览及原操作恢复步骤见 [MCP 实例登记与恢复](../docs/plugins/mcp-operations.md)。
Profile 须符合当前解析器声明的 Schema，安装前须核对独立空环境。

`DEPLOY_PROTECTED_INSTANCES_FILE` 必须显式指向同机保留实例的保护清单；空集合也须明确填写。
其格式和维护方式见[同机实例保护](OPERATIONS.md#同机实例保护清单)。计划冻结清单全文摘要，
候选执行与首次启用持锁复核，拒绝重用保护目录、命令、端口或网络；其他实例停机不解除保护。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[control\_plane/](control_plane)**
  - [\_\_init\_\_.py](control_plane/__init__.py) — Linux 部署控制面；调用方直接依赖各职责模块，包导入不加载执行链。
  - [attempts.py](control_plane/attempts.py) — 核验候选与正式部署尝试的身份、状态转换与重试条件。
  - [build.py](control_plane/build.py) — 部署镜像、BuildKit、实例卷布局与配置预检执行原语。
  - [candidate.py](control_plane/candidate.py) — 候选环境的构建、验收、自检、终止、证据与精确清理事务。
  - [candidate\_postgres.py](control_plane/candidate_postgres.py) — 候选独占 PostgreSQL 的清理清单与恢复；在删除控制登记之前闭合外部资源。
  - [configuration\_activation.py](control_plane/configuration_activation.py) — 从当前实例声明渲染应用节点的 Compose 配置与管理入口。
  - [configuration\_commands.py](control_plane/configuration_commands.py) — 从本次声明编译配置并创建独立的 OCI 实例控制目录。
  - [configuration\_consumers.py](control_plane/configuration_consumers.py) — 工作台软件更新和追加模型绑定的发布边界。已登记用途保留原快照与所有者。
  - [configuration\_engine.py](control_plane/configuration_engine.py) — 核对活动代节点、冻结配置与注册引擎的一致性，再绑定执行器。
  - [configuration\_plan.py](control_plane/configuration_plan.py) — 编译实例声明，生成节点分片、模型目录及各平台的运行输入。
  - [configuration\_provider.py](control_plane/configuration_provider.py) — 在共享推理节点核对机器和容器身份，为指定分片生成只读回执。
  - [configuration\_release.py](control_plane/configuration_release.py) — 在业务节点发布冻结的模型配置；托管的 Web、推理中继和委托的数据服务按登记分工核验。
  - [configuration\_status.py](control_plane/configuration_status.py) — 独立核对编辑区、冻结代及应用和模型实际挂载，草稿错误不会遮挡活动代。
  - [configuration\_switch.py](control_plane/configuration_switch.py) — 按实际服务和准入容量计算切换范围，以持久标记、原子投影和有界等待控制切换。
  - [configuration\_transaction.py](control_plane/configuration_transaction.py) — 管理实例发布锁、冻结的操作输入，以及切换和恢复时使用的文件快照。
  - [contracts.py](control_plane/contracts.py) — 部署控制面的稳定数据合同、状态枚举、诊断与命令协议。
  - [diagnostics.py](control_plane/diagnostics.py) — 构造控制面错误，合并可公开的定位信息并投影脱敏诊断文档。
  - [instance.py](control_plane/instance.py) — 冻结实例身份、宿主策略与正式拓扑投影；不改写源码模板或从安装结果回填期望值。
  - [knowledge\_application.py](control_plane/knowledge_application.py) — 登记正式实例与所属知识实例的应用绑定，供知识生命周期核验应用身份。
  - [knowledge\_query.py](control_plane/knowledge_query.py) — 发布器持有冻结查询绑定与副本；知识库 adapter 核验宿主事实，Compose 管理后端网络附件。
  - [local\_io.py](control_plane/local_io.py) — 部署控制面的有界命令、稳定 JSON、受保护文件与原子写入原语。
  - [management\_runtime.py](control_plane/management_runtime.py) — 随版管理解释器的有界启动核验与明确格式能力；不加载业务应用或调用容器运行时。
  - [model\_registration.py](control_plane/model_registration.py) — 从工作台的本地套接字受理模型注册，在宿主发布冻结配置并保存可重查回执。
  - [model\_transport.py](control_plane/model_transport.py) — 把现有中继的访问限制与实例登记的真实推理端点合成为可热加载的 Caddy JSON。
  - [node\_probe\_script.py](control_plane/node_probe_script.py) — 将只读节点程序和身份解析器随标准输入发送到共享主机。
  - [phase\_execution.py](control_plane/phase_execution.py) — 按顺序注册部署阶段，向运行记录追加有界脱敏的失败证据。
  - [phase\_journal.py](control_plane/phase_journal.py) — 候选和首装的线性阶段记录。操作方负责锁、提交点策略、持久化和实际副作用。
  - [planning.py](control_plane/planning.py) — 从 Profile、源码与宿主事实构造不可变部署计划并核对安装前提。
  - [preparation.py](control_plane/preparation.py) — 标准包的稳定材料准备；冻结选择后仍由原计划、候选和发布事务执行部署。
  - [promotion.py](control_plane/promotion.py) — 部署请求恢复、安装就绪检查、首次启用与失败清理。
  - [runtime\_evidence.py](control_plane/runtime_evidence.py) — 查询已登记发布的容器、入口、网络和服务状态，核对实测证据。
  - [state\_store.py](control_plane/state_store.py) — 部署计划、运行日志、索引、发布快照与恢复状态的持久化边界。
  - [storage.py](control_plane/storage.py) — 已登记 PostgreSQL 实例的宿主命令、候选代次准备与发布前容量核验。
- **[edge\_security/](edge_security/README.md)** — edge\_security TLS、宿主 ACL 与网关生命周期
- **[gateway/](gateway)**
  - [go.mod](gateway/go.mod) — 锁定 Gateway 构建的 Go 模块版本与依赖图，供离线构建和模块安全升级消费。
  - [go.sum](gateway/go.sum) — 记录 Gateway Go 模块及元数据的官方内容校验和，供 Go 校验离线构建输入。
- **[knowledge\_base/](knowledge_base)**
  - **[postgres/](knowledge_base/postgres)**
    - [init\_roles.sql](knowledge_base/postgres/init_roles.sql) — kb-postgres-init-once 的离线角色/数据库初始化。仅以 initdb 的本地 peer 超级用户执行。
    - [kb-postgres-init-once](knowledge_base/postgres/kb-postgres-init-once) — 空 PGDATA 的唯一离线初始化入口；不监听 TCP，不运行 schema migration。
  - [\_\_init\_\_.py](knowledge_base/__init__.py) — 知识库宿主部署材料及安装路径校验。
  - [binding\_probe\_artifact.py](knowledge_base/binding_probe_artifact.py) — 从固定探针入口及实际导入依赖生成 root-owned `kb-binding-probe` 自包含安装制品。
  - [Dockerfile.docling-worker](knowledge_base/Dockerfile.docling-worker) — 只从候选锁登记的 linux/amd64 基础镜像和离线制品输入构建一次性解析任务。
  - [Dockerfile.project-service](knowledge_base/Dockerfile.project-service) — 只从冻结 linux/amd64 基础镜像和离线 wheel 清单构建知识任务及应用共用镜像。
  - [embedding.py](knowledge_base/embedding.py) — 根据实例的托管边界选择 TEI 制品。向量语义由知识引擎统一编译。
  - [external-embedding-images.json](knowledge_base/external-embedding-images.json) — 按知识库候选摘要和外部镜像 ID 登记实测通过的嵌入运行组件，供实例编译与节点导入核对。
  - [host\_python\_archive.py](knowledge_base/host_python_archive.py) — 解析宿主 Python 导入关系，生成应用入口和标准库的确定性归档。
  - [install\_linux.py](knowledge_base/install_linux.py) — 安装隔离知识实例及运行制品；统一入口初始化或验证数据库目录。
  - [install\_query.py](knowledge_base/install_query.py) — 安装查询资料，按实例的共用设置冻结任务模型和独立凭据。
  - [install\_support.py](knowledge_base/install_support.py) — 验证 Linux 安装输入与候选身份，执行白名单命令并写入受管文件。
  - [install\_tasks.py](knowledge_base/install_tasks.py) — 安装知识任务的固定宿主入口、离线输入和 systemd 单元；不接受业务任务或任意命令。
  - [instance\_directory.py](knowledge_base/instance_directory.py) — 核对本节点的知识实例归属，串行准备属于同一代次的部署资源。
  - [kb-one-shot-runner-v1](knowledge_base/kb-one-shot-runner-v1) — 固定单次任务分发器：不读取 PATH、环境 payload 或兼容别名。
  - [kbctl\_launch\_artifact.py](knowledge_base/kbctl_launch_artifact.py) — 从固定宿主入口及实际导入依赖生成知识库 launcher 的自包含安装制品。
  - [network\_preflight.py](knowledge_base/network_preflight.py) — 在知识安装产生副作用前核对 Docker 网络和宿主 IPv4 路由占用。
  - [oci\_data.py](knowledge_base/oci_data.py) — 在知识实例所属节点安装 PostgreSQL、Qdrant 和本地存储策略。
  - [oci\_task\_storage.py](knowledge_base/oci_task_storage.py) — 为 OCI 控制端和独立任务提供同一个宿主可见的私有 tmpfs。
  - [postgres\_init\_profile\_artifact.py](knowledge_base/postgres_init_profile_artifact.py) — 为 PostgreSQL 初始化生成只读安装网络制品；镜像模板不替代实例计划。
  - [precompile\_docling\_pdf.py](knowledge_base/precompile_docling_pdf.py) — 在离线镜像构建时载入 PDF 管线，将它延迟使用的依赖编译为校验哈希的字节码。
  - [runtime\_mounts.py](knowledge_base/runtime_mounts.py) — 生成知识任务目录规则，核对恢复材料的持久来源及运行时绑定。
  - [scan\_engines.py](knowledge_base/scan_engines.py) — 准备原件和规范正文扫描共用的离线镜像、签名和阶段配置。
  - [ssh-restic-v1](knowledge_base/ssh-restic-v1) — 只使用锁定 Restic OCI 导出的 SSH 与私有 musl 库；参数由受管任务构造。
  - [verify\_docling\_build\_inputs.py](knowledge_base/verify_docling_build_inputs.py) — 构建期离线核对候选锁登记的 Docling wheel 与模型文件清单。
  - [verify\_project\_build\_inputs.py](knowledge_base/verify_project_build_inputs.py) — 核对项目服务与 Docling 镜像共用的项目 wheel，以及项目服务完整依赖清单。
- **[ocr/](ocr)**
  - [\_\_init\_\_.py](ocr/__init__.py) — OCR 专用推理服务部署源码；仅在隔离模型环境中运行。
  - [server.py](ocr/server.py) — 受控二进制入口与单工作进程生命周期；不接入账号、历史库或请求指定的文件路径。
  - [unlimited\_decode.py](ocr/unlimited_decode.py) — Unlimited-OCR-2 原生单图解码的块汇总复用；不改变路由、精度或生成参数。
  - [worker.py](ocr/worker.py) — 独占 CUDA 上下文的原生单图工作进程；主应用不导入模型依赖。
- **[standalone/](standalone/README.md)** — 单机工作台容器版
- **[windows\_local/](windows_local)**
  - [run.ps1](windows_local/run.ps1) — 从仓库根调用正式 Python 启动器，并把其余参数原样转交。
  - [show\_config.ps1](windows_local/show_config.ps1) — 从仓库根只读展示启动器解析后的脱敏配置。
- **[workbench\_host/](workbench_host/README.md)** — 工作台安装与维护
- [\_\_init\_\_.py](__init__.py) — lyraflock Linux 部署控制面包。
- [application\_identity.py](application_identity.py) — 解析安装输入指定的应用身份，供知识资料 ACL 和模型投影共用。
- [APPLICATION\_POSTGRES.md](APPLICATION_POSTGRES.md) — 安装生产实例、候选实例或工作台实例使用的应用 PostgreSQL 时，都调用 scripts.operations.runtime.application\_postgres\_install。这个安装程序负责创建全新的集群，按职责分别创建数据库角色，并登记受管实例。准备和发布 Schema 时，请使用 scripts.operations.storage\_generation。知识库使用的数据库由知识库安装器单独管理。
- [application\_postgres.py](application_postgres.py) — 生产控制面的显式 PostgreSQL 资源绑定；只读登记，不猜测或访问活动数据库。
- [application\_postgres\_installation.py](application_postgres_installation.py) — 应用 PostgreSQL 安装输入的读取与绑定投影，供部署控制面和首装执行器共用。
- [backend-runtime-modules.json](backend-runtime-modules.json) — 声明 backend 镜像获准进入角色源码闭包的 Python 入口模块，供运行源码 stager 和容器安全测试校验。
- [backend.Dockerfile](backend.Dockerfile) — 以同一受控 DAG 构建非特权 backend 与同源受治理 operations 镜像。
- [backend.Dockerfile.dockerignore](backend.Dockerfile.dockerignore) — backend/operations 只发送 Dockerfile 的静态输入闭包。
- [bounded\_subprocess.py](bounded_subprocess.py) — 以固定内存上限并发排空外部进程的标准输出与标准错误。
- [buildkit\_transport.py](buildkit_transport.py) — 按宿主所选 IPv4 默认出口上限收窄专用 BuildKit 链路，并核验嵌套 MSS。
- [buildx\_client.py](buildx_client.py) — 按源码供应链绑定项目 Buildx，隔离宿主插件及各执行身份的客户端状态。
- [buildx\_identity.py](buildx_identity.py) — 投影 Docker mirror，并核验项目专用 Buildx/BuildKit 身份与配置。
- [Caddyfile](Caddyfile) — 工作台按连接来源限制访问，关闭动态管理与持久化。
- [cli\_catalog.py](cli_catalog.py) — 登记部署命令、参数、帮助和处理器键，供文档、实例入口与解析器共用。
- [cli\_commands.py](cli_commands.py) — 绑定部署命令处理器，构造人工和机器入口的参数解析器。
- [cli\_contract.py](cli_contract.py) — Operator CLI 的参数、执行、交互、输出与帮助合同。
- [cli\_handlers.py](cli_handlers.py) — 部署命令处理器；把参数和交互请求交给拥有事实与事务的控制模块。
- [cli\_presentation.py](cli_presentation.py) — Operator 终端能力、交互端口与安全 Human Presenter。
- [deploy.py](deploy.py) — lyraflock 部署 CLI 的进程入口、执行上下文与结果输出。
- [deployment\_export.py](deployment_export.py) — 在明确实例内采集有界部署清单；静态事实、运行观察与文件交付分别表达。
- [docker-compose.yml](docker-compose.yml) — 编排工作台后端和 HTTPS 网关，绑定用途独立的 PostgreSQL Secret、宿主卷和受限网络。
- [edge\_probe\_control.py](edge_probe_control.py) — 在受限 operations 容器中执行唯一的无凭据正式 TLS 边缘探针。
- [edge\_public\_identity.py](edge_public_identity.py) — 稳定读取部署控制面使用、但不注入业务容器的 TLS 公共身份。
- [env.template](env.template) — 本文件投影 resolved env 键闭集、操作者安全默认值和派生空键；控制器生成 release/deploy/.env。禁止把本模板复制后作为正式输入，也禁止在其中保存 token、provider 凭据、备份密钥或生产路径值。正式发布只接受获准访问工作台的客户端 IPv4 /32；隔离候选的绑定和网络由拓扑策略派生。
- [evidence\_contracts.py](evidence_contracts.py) — 统一运维证据查询的时间、数量和公开文档合同。
- [evidence\_control.py](evidence_control.py) — 统一编排活动发布、Docker stdout 与双 PostgreSQL 的只读证据查询。
- [evidence\_metrics.py](evidence_metrics.py) — 按已读窗口汇总登记终态及耗时；指标维度不含业务引用、路径或自由文本。
- [evidence\_sources.py](evidence_sources.py) — 统一证据查询的宿主只读来源适配器。
- [gateway-entrypoint.sh](gateway-entrypoint.sh) — 校验网关允许的来源 CIDR、清除代理环境后，以原参数启动网关进程；不读取任何 Secret。
- [gateway.Dockerfile](gateway.Dockerfile) — 构建锁定 Caddy 的非特权网关镜像；常驻进程与网络入口只由 Compose 运行规格定义。
- [gateway.Dockerfile.dockerignore](gateway.Dockerfile.dockerignore) — Gateway 构建上下文默认拒绝，只开放运行入口、配置和当前 Go 依赖锁。
- [GOVERNANCE.md](GOVERNANCE.md) — 部署时，哪些信息由管理员提供，哪些由系统计算，哪些操作必须一起提交？本文逐项说明这些规则。部署程序、运维手册、配置参考和测试应当遵循同一套规则。如果缺少输入、无法确认各项输入是否匹配，或不同来源的证据互相矛盾，请停止操作。
- [host\_file\_security.py](host_file_security.py) — 提供部署宿主稳定文件读取、root 独占父链与存储状态投影。
- [install\_system\_packages.py](install_system_packages.py) — 在断网镜像构建中验真并安装冻结系统包，保持原 Python 解释器字节不变。
- [instance\_engine.py](instance_engine.py) — 将节点计划登记的引擎绑定到同一次部署的 Docker 命令。
- [instance\_entry.py](instance_entry.py) — 实例命令入口的固定绑定、归属证明与占用查询；不执行或接管未知入口。
- [json\_contract.py](json_contract.py) — 部署控制面共享的规范 JSON 与有界连续后缀原语。
- [log\_streams.py](log_streams.py) — 校验日志查询、投影有界脱敏事件，采集并回收容器日志进程。
- [model\_configuration.py](model_configuration.py) — 模型配置命令的实例定位、请求编码与回执核对。
- [model\_projection.py](model_projection.py) — 以登记的应用身份读取模型配置和凭据，编译资料评测任务的模型绑定。
- [network\_control.py](network_control.py) — 实例网络查询的宿主编排；复用登记身份和有界查询，不创建容器或探测外部网络。
- [network\_dependencies.py](network_dependencies.py) — 只读投影当前实例已登记的存储及知识服务；不枚举其他实例或执行备份。
- [network\_inventory.py](network_inventory.py) — 从 Docker inspect 与 iproute2 清单识别桥接设备及其内核本地路由。
- [network\_presentation.py](network_presentation.py) — 网络查询的纯人工视图；完整展示公开参数和定位，不做文件或进程查询。
- [node\_services.py](node_services.py) — 在角色所属节点协调实例的 Compose 项目，并核实已登记的共享服务身份。
- [node\_transport.py](node_transport.py) — 将已登记 Compose 的公开容器交给实例 systemd，并按所属网桥管理路径 MSS。
- [oci-content-broker](oci-content-broker) — OCI 部署交付的资料代理入口。启动者通过 FD 交付目录、操作身份和授权通道。
- [operations-runtime-modules.json](operations-runtime-modules.json) — 声明 operations 镜像获准进入角色源码闭包的 Python 入口模块，供运行源码 stager 和容器安全测试校验。
- [OPERATIONS.md](OPERATIONS.md) — 本手册介绍受管部署中的镜像、部署控制、节点和存储配置。使用单机包时，请按单机手册安装工作台、排查运行问题或加密备份数据。
- [operator\_control.py](operator_control.py) — 提供面向维护者的发布前置检查、运行态查询、诊断和受控运维操作。
- [otlp\_evidence.py](otlp_evidence.py) — 从受限证据事件生成 OTLP/HTTP JSON；仅编码已观察的日志、Span 和父级。
- [path\_dependencies.py](path_dependencies.py) — 从部署 Profile 的既有字段合同说明宿主路径用途，不扫描目录或读取凭据。
- [plugin\_configuration\_files.py](plugin_configuration_files.py) — 复核正式插件配置目录的宿主身份，保证根控原子轮换与 backend 只读访问共存。
- [plugin\_management.py](plugin_management.py) — 宿主插件管理绑定唯一实例；在线策略配置与停服期间的 MCP 登记使用不同入口。
- [postgres\_backup.py](postgres_backup.py) — 宿主备份命令边界：核对登记绑定并构造固定模块调用；不读取数据库 Secret。
- [protected\_instances.py](protected_instances.py) — 稳定读取 root 管理的同机保护清单，核对调用方资源并返回供部署计划冻结的原文摘要。
- [quickstart.md](quickstart.md) — 这份指南介绍如何在 Linux amd64 上安装工作台、登录管理员账号、连接文本服务，并让一个已发布的智能体完成任务。如果已有站点账号，请直接使用管理员提供的地址登录，跳到运行第一项任务。English quick start
- [release\_log\_history.py](release_log_history.py) — 基于登记发布的安装回执定位日志段，保留容器回收或历史不可读的覆盖缺口。
- [runtime-policy.json](runtime-policy.json) — 声明边缘入口的 TLS、ACL、Compose、systemd 与 PKI 安全策略，供部署预检和边缘运行校验消费。
- [runtime\_module\_authorization.py](runtime_module_authorization.py) — 把角色镜像的正式 `python -m` 命令约束到现有 runtime module 合同。
- [support\_evidence.py](support_evidence.py) — 从同次 evidence 快照导出已登记元数据，对未知事件只交付数量和出现位置。
- [system-packages.lock.json](system-packages.lock.json) — 锁定镜像系统包、Debian 官方签名索引和 Python 安装工具，供断网升级与完整资产分发消费。
- [temporary\_container.py](temporary_container.py) — 创建并拥有一次性容器；按完整对象身份启动，在独立预算内回收并证明缺席。
- [tool\_management.py](tool_management.py) — 宿主只读工具查询：静态目录不依赖业务环境，实例检查交给选定软件的登记入口。
- [workbench-compose-setup-modules.json](workbench-compose-setup-modules.json) — 限定单机容器安装镜像的 Python 入口，供构建工具收集安装与维护所需的源码。
- [workbench-compose.Dockerfile](workbench-compose.Dockerfile) — 仅构建 Linux amd64 单机工作台和一次性初始化工具。两个目标共享同一份安装好的项目。
- [workbench-compose.Dockerfile.dockerignore](workbench-compose.Dockerfile.dockerignore) — 前端和初始化脚本均使用已核验的独立构建上下文。
- [workbench.Dockerfile](workbench.Dockerfile) — 工作台直接消费同一发布的正式运行镜像。部署层用已核验的 OCI 摘要绑定 BACKEND\_IMAGE。
- [workbench.Dockerfile.dockerignore](workbench.Dockerfile.dockerignore) — Python 服务已由后端安装包提供。工作台镜像额外接收独立的静态资源和内容代理。
- [workbench\_erasure.py](workbench_erasure.py) — 从工作台的真实数据库登记和 Compose 实例发布永久删除所需的应用绑定。
- [workbench\_journal.py](workbench_journal.py) — 从宿主工作台后端的 systemd journal 读取历史并持续跟随脱敏日志。
- [workbench\_oci.py](workbench_oci.py) — 按实例登记的知识库路径和应用配置生成工作台服务。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
