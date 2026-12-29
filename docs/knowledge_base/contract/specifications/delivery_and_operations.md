<!-- document-lifecycle: frozen -->

# 知识库实施与交付合同

本文是当前合同的唯一交付说明，只回答五个问题：按什么顺序实施、管理命令怎样执行、允许部署哪些运行单元、数据怎样删除和恢复、凭什么允许启用。业务对象和状态由各专题所有者定义；精确组件、版本、镜像和文件摘要只读取 [`candidate-lock.json`](../candidate-lock.json)。

<a id="delivery-boundary"></a>

## 1. 实施输入与本文职责

本文区分首次安装、运行期核验和真实环境证据。实例初始化见下节，
源码及测试归属见第 2 节；[网络、卷与凭据](#container-network-and-volume-contract)、
[资产准备与发布](#asset-preparation-and-publication)、[安装身份](#installation-identity)
和[验收](#verification-matrix)分别维护各自细则。

本文引用的候选服务名、网络名及宿主路径均为逻辑角色；实际资源由实例安装记录映射。
容器内路径保持合同定义，宿主操作须使用[安装身份](#installation-identity)登记的物理资源。

### 1.1 固定实施输入

#### 数据库基线与安装范围

知识数据库采用单一 PostgreSQL `knowledge_base` 建库基线，包含 `kb_control` 和 `kb_catalog`。`apply_catalog_schema` 只初始化空库或精确重开当前目录，已有业务数据保持原样。
应用会话存储遵循[查询回答规范](query_and_answers.md)，支持按当前完整结构初始化空库或精确重开，遇到未知结构拒绝启动。

空库显式安装一次。重启时只核对目录、实例身份和权限。发现结构差异或提交结果未知时，停止操作并核查原作业。

本文规定源码路径、服务、网络、卷和任务的安装及执行条件。实际部署以安装记录和运行检查为准。机器锁要求的实际环境和制品齐备后，对应入口才能开放。

#### 离线引导与源码信任

隔离 Linux 的持久知识服务由仓库安装入口维护：

root 使用锁定 Python 3.12.10 执行标准库引导入口。入口从任务资产指定的构建清单选择唯一项目 wheel，
核验受信部署源码、候选摘要及工具链，然后在独占临时环境离线安装，再由新解释器加载业务安装器。
正式核心不从检出的 `src` 注入；JSON 的 `source_root` 必须指向本次受信部署检出。
知识任务运行时从精确镜像导出、验真的同版 Python 发布到实例登记的 `runtime_root/python`。
首装从独立目录、空数据库和新的凭据开始。完整核验所有任务入口后方可启用实例。
装配失败时收回本次授权并停止本次启动的相关单元。保留现场和数据，核清归属后再用新的目录和实例名安装。
工作台实例的组合顺序、工作台环境及入口恢复由[宿主安装说明](../../../../deploy/workbench_host/README.md#制品准备与安装顺序)维护。
只读 `--preflight-static` 可创建并释放私有候选依赖环境，不发布运行文件或变更服务。

源码信任检查覆盖部署入口、脚本与 Git 元数据。普通源码中的链接仍被拒绝。
工作台前端使用 `frontend/package-lock.json` 锁定依赖，安装时只读取经过校验的前端制品。

```sh
/absolute/repository/.venv/bin/python -IBS /absolute/repository/scripts/install_knowledge_linux.py --config /absolute/knowledge-installation.json \
  --task-assets /absolute/task-assets.json
# TARGET_UNIT、JOURNAL_NAMESPACE、POSTGRES_UNIT 从该实例的 instance_resources 读取。
systemctl status "$TARGET_UNIT"
journalctl --namespace="$JOURNAL_NAMESPACE" -u "$POSTGRES_UNIT"
```

#### 持久服务与任务资产

环境字段的唯一定义在 [KnowledgeInstallation](../../../../deploy/knowledge_base/install_linux.py)。
安装文件由 root 保存，指定隔离实例、已核对的构建清单、本地镜像和模型位置及 GPU UUID；
`protected_instances_file` 必须指向 root 管理的同机实例保护清单，格式见
[部署运维](../../../../deploy/OPERATIONS.md#同机实例保护清单)。预检核对独占根、三张网络和管理端口，
知识服务安装器在写入实例数据或发布服务制品前再次核对原摘要，并将 `protected_instances_digest` 写入完整安装记录；
初次输入可省略该摘要，已有摘要时必须严格匹配。停机或删除容器不会解除清单保护。
安装器不联网下载、不修改 Docker 全局配置、不覆盖其他实例占用的网络，也不清空已有数据库。
嵌入服务使用已配置的 NVIDIA CDI，并随模型安装候选锁拥有的长度配置，不能仅复制上游模型文件。
安装时核对这些不变资产；日常服务启停、页面读取和知识请求不重复进行安装或全量摘要检查。

首次安装只对空数据库目录执行既有 PostgreSQL 初始化器，再调用唯一知识库基线读取器。
发现已占用的服务名、非空根目录或不明确的实例归属时终止安装。任何已有容器和数据均须保留。
作业诊断保存在隔离实例内。客户端断开后应检查原作业、数据库和实际挂载状态。
持久服务安装成功仅表示这一步完成，仍须验收固定后台操作、工作台和资料处理全流程。

固定任务入口由同一安装命令的 `--task-assets /absolute/task-assets.json` 参数安装，
字段由 [KnowledgeTaskAssets](../../../../deploy/knowledge_base/install_tasks.py) 定义。
其中可选 `query` 项由 [KnowledgeQueryAssets](../../../../deploy/knowledge_base/install_query.py) 定义，
指定已核对的时区 wheel。安装器校验原查询资产、建立本实例的应用网络并生成查询只读挂载清单。
模型部署绑定由统一应用 Settings 解析，再投影到评测使用的 provider 配置及单独凭据文件。
生成策略在评测受理时解析为完整任务快照，随原输入制品传递；执行器不读取最新策略或应用配置数据库。
不另建生成模型清单或第二套端点配置。安装成功不表示模型、校准、评测或版本启用已通过验收。
工作台使用[组合首装](../../../../deploy/workbench_host/README.md#制品准备与安装顺序)，
在同一次安装中提供并核验 `query` 查询资产。缺少资产时不得启用工作台。
固定控制容器的地址由宿主进程锁独占，等待在短期凭据和容器创建前完成，清理完成后释放。
任务由固定 systemd 单元启动，控制槽位通过宿主锁协调，失败重试不能争抢地址。
宿主入口将 `SIGTERM`、`SIGINT` 作为本次停止请求，资源身份交接与完整收尾期间延期处理。
broker 监督、容器缺席核验和凭据清理完成后才释放控制槽；入口仍拥有信号时，真实清理失败优先于停止退出码。
资源关闭后逐个恢复原信号处理器；各处理器恢复成功即交回对应所有权，此后的新信号遵循原处理器。
固定任务单元使用 `SendSIGKILL=no`，执行与收尾仍受原阶段期限约束。停机命令超时会报告失败，
安装前必须核对单元状态、主进程、控制进程和实际 cgroup 全部子层级；仍有执行者时不能改动运行环境。
Python 环境创建及依赖、核心 wheel 安装的子进程固定使用 `022` 掩码，保证服务账户可读取代码。
这不修改安装进程的掩码；临时安装父目录、凭据和配置继续按各自 owner 的私有权限处理。
宿主启动器与绑定探针从选定 wheel 装配各自静态导入闭包的源码与构建时字节码，
类型声明和脚本专用分支不扩张模块依赖。标准库由同版宿主 Python 的已核安装清单生成一份
`runtime_root/python/lib/python312.zip`，沿用 CPython 的原生查找路径；两个入口不重复收纳标准库。
归档编译入口可达模块及早期编码包，并保留所选包的完整源码和资源，避免包内未预编译子模块失去来源。
扩展库、旁缓存和第三方包不进入归档。所有归档成员使用规范相对名称，不记录构建机路径。
源码与字节码一起由整个归档摘要认证，字节码使用 unchecked-hash 格式，避免短进程反复读取源码
计算缓存哈希；源码哈希本身不能认证字节码载荷。标准库字节码不压缩，早期启动无需解压模块代码。
项目服务镜像在依赖层和核心 wheel 层构建时生成 checked-hash 缓存。
Docling 镜像在离线依赖层用已核验的模型初始化文本 PDF 管线，把转换器和管线实际加载的第三方 Python 源码预编译为带源码哈希校验的字节码。构建无需输入文档。每份原件在自己的只读解析容器中完成核对和转换。
宿主入口禁止写共享缓存，
未收纳的标准库顶级模块按下述源码边界处理。类型注解不触发无关运行服务装配，命令可用范围由领域合同统一拥有。
同一次宿主启动将 launcher 和项目镜像的只读核验合并为一次 probe 进程调用，仍逐项重算并核对
原证明、输入摘要、入口身份及安装记录。组合请求只允许已登记且不重复的运行核验，不能执行安装发布。
项目镜像证明只能由同一组合对象、完整基线和观察时刻领取一次；后续调用重新核验，不跨调用缓存权限结论。
探针请求最多 4 KiB，标准输出与标准错误合计最多 1 MiB，超限时立即停止读取并回收该进程。
失败分类只采用不超过 4 KiB 的结构化安全诊断，不转发原始输出；请求写入、响应读取和进程退出共用调用期限。

#### 宿主 Python 与账户

知识任务的宿主 Python 版本由 `release/current.json` 锁定。当前 Linux 交付从本次已按候选锁
构建并核对精确 RepoDigest 的 `project-service` 镜像中导出 `/usr/local` 的 Python 3.12.10，
`task-assets.json` 的 `python_runtime_root` 指向仓库外、root 接管的导出目录。资产准备阶段记录
来源镜像与基础镜像摘要、导出文件清单和摘要；安装器只核对候选路径、解释器、共享库、标准库的
root 身份与权限，并在来源路径实际运行 `memfd_create` 密封与 `pidfd_open` 探针，
不能把能力探针当作来源镜像摘要证明。
工作台首次安装前，由应用安装方按 `application_instance_resources` 创建实例的无登录系统账号，
`operator_account` 填入该账号名。知识任务安装器双向核验名称、UID、主组、home 和 shell，
查询 ACL、绑定探针和模型配置投影统一使用该账号的实际 UID/GID，不另建固定工作台账号。
`operator_account=null` 用于容器正式实例，保持 root 管理且不向工作台账号授予该实例的 sudo 组权限。
查询文件仍使用容器固定 UID，其实例根保持 root 私有；宿主工作台不取得该根的遍历权限。
原生操作者使用有效 POSIX 账号名，UID 不小于 `1000`；名称与 UID 归属、`/nonexistent` home
及 `nologin` shell 均须核对一致。账号缺失或身份冲突在安装变更前拒绝，安装器不改写原账号身份。
查询 ACL 与工作台进程必须使用同一登记账户。
发行件按原 `bin/`、`lib/` 相对结构安装到 root 受管的 `runtime_root/python`；固定启动器与
绑定探针的 shebang 均指向该解释器，不覆盖 `/usr/bin/python3.12` 或系统共享库。
来源发行件不能自带优先加载的 `lib/python312.zip`，以免实际执行代码偏离已核源码树；同名文件、目录或链接
在能力探针执行前拒绝。来源中没有对应源码的旁字节码同样在能力探针前拒绝，有对应源码的旁缓存不复制。
安装器先装配标准库源码与共享库，发布标准库归档后再部署解释器。
归档由 root 独占管理，使用规范实路径、单链接普通文件和 `0644` 权限，禁止覆盖不同内容。
宿主制品与候选 Python 能力探针均使用 `-IBSXpycache_prefix=/dev/null`，
隔离环境和 site 加载、禁止写缓存，并从解释器启动起将源码缓存定位到不可作为目录的 `/dev/null` 下。
`encodings` 在入口代码之前从受管标准库归档加载，未归档源码也不读取共享缓存。
归档入口只用内建、冻结模块核对该启动策略及 `/dev/null` 的非链接字符设备身份，明确拒绝文件系统上的
无源码字节码加载。其他受信进程生成、清理或重建源码旁缓存不会改变这些入口执行的代码及绑定摘要。
依赖观察核对受管标准库归档的整体摘要，以及本次实际从归档外加载的宿主源码、扩展和共享库，
不扫描整个标准库。合法空 Python 源文件可用，
可执行文件和库仍须非空，所有执行成员继续满足原路径、所有权、权限和稳定读取约束。

宿主内核、受管解释器及其动态加载器、标准库归档、早期未归档源码和 `/dev/null` 属于安装建立的可信根。
探针在完成依赖比较前已经使用这些基础能力，因此运行探针不能自证一个已被替换的解释器或被攻破的宿主。
安装来源与 root 管理边界不变；普通任务只核对已有安装记录，不能自动采纳当前现场为新的可信基线。
启动失败仍使用退出码 `78` 和原 `launcher_binding_unavailable` 代码，附带有界位置诊断：
`BindingEvidenceMismatch` 表示完整且身份已核的记录与当前证据不一致，`BindingProbeExecutionFailure`
表示探针没有完成有效响应。前者也可能由真实依赖或授权变化引起，不能一律解释成缓存问题；未识别原因保持未知。
调用方只识别严格、有界的安全诊断，不转发子进程原始输出、异常正文或运行路径。
sudo 插件目录观察使用固定 C locale 的原生配置及编译参数，不按发行版目录猜测。
编译参数显示中的无关 `-v` 及自由提示、通知文字不参与目录推导；自由文字之后出现目录或链接
控制项时，参数边界已无法证明，观察失败。实际插件库及配置仍按原文件身份与摘要核对。
安装后以同一探针复核锁定版本、登记的 `runtime_root/python` 前缀和该目录加载的共享库。
源码构建目录、镜像验证记录和 OCI 目录均来自同一次已有构建。Buildx 的外层导出索引与实际镜像索引
分别处理；安装阶段使用只读挂载指向构建记录指定的原始索引，不改写原导出或再次复制镜像层。

#### 任务调度与重启恢复

安装器管理固定启动器、受限 sudo 规则、运行目录及导入、构建和后台任务单元。
挂载和目录由 systemd 在重启后恢复，尚未领取的导入与构建沿用操作引用启动；构建已绑定工作进程后禁止接管，
进程退出时由维护者取消原尝试，完成撤权和清理后建立新尝试。阶段期限仍由请求入口负责，
不由 systemd 对未知结果重复执行。任务安装只写入后台服务和计时器，不提前启动；受管 `start`
启用除评测外的已安装计时器，评测计时器只在校准发布物通过宿主核验后启用。受管 `stop` 停止全部知识任务计时器。
尚未校准时，工作台和查询服务可以启动，评测计时器保持停用。
当前制品记录、文件权限、策略规范或同制品校准核验错误仍拒绝启动，不能把完整性错误当作待校准。
宿主路径必须是绝对实路径，systemd 挂载路径不接受空白、百分号或引号等配置语法字符。

运行 tmpfs 上限为 2 GiB，独立凭据 tmpfs 为 64 MiB；容量上限不预占内存。
逻辑目录 `/run/lyraflock-kb/task-broker-state`、`task-input` 和 `task-result` 是父 tmpfs 下的三个受管读写 bind 子挂载，
来源为逻辑状态根 `/var/lib/lyraflock-kb/` 下的同名 root 私有目录；来源与目标均映射到所属实例。父 tmpfs 先启动，子挂载明确依赖父挂载；
systemd 在已挂载的父目录内创建子目标，不能依赖被父 tmpfs 遮蔽的底层占位。安装、启动及停服卸载前
均核对来源与目标的设备和 inode、精确挂载点、读写与非内存文件系统。正常停服只卸载绑定，保留 owner、
sidecar、create-intent、密封输入、生产者上下文和待核结果，供同版恢复对账；Secret、socket 与操作 scratch
仍在 tmpfs。任一恢复来源缺失时不得创建空目录冒充原账本；已丢失的原始字节不能从数据库或容器标签补造。
`runtime_layout` 声明固定运行目录，runtime preparation 在任务单元启动前以 root 私有权限建立
`qdrant-task` 和 `access-change-task` 等暂存根。引擎只创建原 outbox 子目录；请求路径由任务代码和
原 outbox 身份派生，并与冻结 mount 核对。暂存根重启后可以重新建立，不据此重建已丢失的任务输入。
内容代理的操作目录按锁定的单份最大扫描输入和 16 MiB 元数据余量检查空间。ClamAV 特征库位于只读安装目录。
实例及运行父目录保持 root 私有权限，内容代理不得假设隔离环境必定位于 `/tmp`。

#### 安装核验与日常运行核验

镜像安装步骤执行完整输入和 OCI 核验。日常调用通过 `verification_scope=runtime` 复核原安装记录
对应的候选、源码提交、实际探针和输入摘要，保留原核验时间；不重复读取全部镜像层和构建资产。
启动器账户、sudo 权限及单元配置仍在运行时核对。缺少安装记录或身份变化时，运行核对失败，
应停止相关任务并核验当前安装和完整备份。

#### 新实例检查与运行隔离

实例资源记录 schema `3` 将候选声明、版本摘要、应用读取者、容量配置、查询挂载声明及绑定校验记录
保存到实例运行根下的 `artifacts/<generation>` 目录，`generation` 取自登记的 `runtime_root` 末级标识。
解释器及宿主入口使用该 `runtime_root`，两类路径由同一个资源映射生成；运行代次与实际源码身份的区别
见[安装身份](#installation-identity)。数据、凭据和维护账本均按实例隔离。

安装器在静态检查与准备阶段分别验证隔离根为空。创建服务前确认名称未占用。
只接受本次创建返回的容器 ID，逐项核对镜像、只读模型挂载、CDI 设备、网络、权限和环境变量。
任务恢复目录须为新建或为空的 root 私有目录，已有任务记录由原实例处理。
PostgreSQL 在初始化后按实例网络计划核对完整端点和 HBA，验证成功后才安装目录结构。
BM25 文档参数同时用于索引写入和查询，两处声明必须一致，参数变化须重建知识索引。
独立发布候选使用后端 descriptor 的 `candidate_network_addresses`，为两张知识网各保留 `.21`，
正式后端仍使用 `.20`，评测地址独立保持。一套知识实例同时只能接入一个查询候选；
发布前必须核对实际占用，不能借其他候选或评测地址接管资源。
候选查询仅获准从数据网的精确 `/32` 以 `kb_query_reader` 连接，使用既定认证方式；其他角色、拒绝项及服务镜像保持原约束。
安装器只读核对 PostgreSQL 容器的完整命令、配置路径和挂载，
并确认实际 PGDATA 中的 HBA 与创建制品及当前网络计划一致。数据与 HBA 配置路径必须指向
同一已核 PGDATA；其他来源、配置路径、挂载或容器身份漂移均拒绝。
完整服务记录在镜像和查询资产装配后提交。是否启用还需检查工作台及其所属目标的实际状态。
目录结构缺项、权限漂移或多余对象均会导致核验失败，不自动清空数据。

宿主程序只登记固定分流入口，构建时沿实际模块导入关系读取同一选定 wheel 的知识实现和中立合同依赖。
PostgreSQL manifest 与 SQL 闭集也来自同一 wheel；probe 绑定实际生成 launcher 的摘要，不重新从源码构建。
非 Python 资源保持明确清单，延迟装配入口由相应宿主功能拥有；不手工复制完整源码文件列表。
构建不执行被读取的源码，也不在运行时扫描目录；隔离制品导入验证需覆盖真正的宿主模块。

### 1.2 唯一所有者

| 交付所需事实                             | 唯一来源                                        | 本文只负责                 |
|------------------------------------------|-------------------------------------------------|----------------------------|
| 合同编号和术语                           | [合同索引](README.md)                           | 核对运行依赖与对应检查范围 |
| 知识库空间、命令、数据库、知识版本和恢复 | [控制面规范](control_plane.md)                  | 在进程、任务和卷中实现     |
| 权利、分类、撤权和删除要求               | [治理规范](governance.md)                       | 落实删除时线和备份限制     |
| 资料导入与构建交接                       | [导入与构建](import_and_build.md)               | 落实隔离任务和存储         |
| 查询、访问控制、引用和会话存储           | [运行时规范](query_and_answers.md)              | 落实资源、网络和测试       |
| 数据集、评测项目和阈值                   | [评测规范](evaluation.md)                       | 落实一次性评测任务         |
| 组件和精确制品                           | [`candidate-lock.json`](../candidate-lock.json) | 只按固定机器键部署并核对   |
| 组件选择与信任边界                       | [架构与选型](../architecture_and_selection.md)  | 落实部署并核对环境证据     |

发生冲突时，业务含义以对应专题所有者为准，精确机器值以 `candidate-lock.json` 为准。交付文档不得复制第二套状态表、字段表、版本摘要或评测阈值。

### 1.3 四条不得违反的规则

1. 每份知识资料和每次操作都必须且只能属于一个知识库空间（`KnowledgeSpace`），数据库和请求统一用 `space_ref` 标识。
2. 私有与公共空间共用运行单元、数据库、网络和卷；数据始终按 `space_ref` 分开。
3. 会话范围只使用 `audience_kind + organization_context_ref + use_context`：`organization_private` 要求组织上下文非空，`platform_public` 要求为空。
4. 现有 `authorization_space_ref` 只负责应用会话隔离，不能充当知识库空间键。

跨空间来源、材料、知识版本、集合、缓存、证据或回答引用必须由数据库约束和服务端查询同时拒绝。私有未命中不得改查公共空间，公共未命中也不得改查私有空间。

### 1.4 阅读路径

| 读者       | 首读                                                     | 随后核对                   |
|------------|----------------------------------------------------------|----------------------------|
| 运维与验收 | [运行依赖](#runtime-dependency-chain)                    | 控制、资料、查询与恢复边界 |
| 平台工程师 | [容器、网络与卷](#container-network-and-volume-contract) | 资源和凭据矩阵             |
| 操作者     | [本机命令](#secret-role-and-one-shot-task)               | 启用、停用和恢复步骤       |
| 测试负责人 | [检查范围](#verification-matrix)                         | 实际观察与部署证据         |

### 1.5 机器锁导航

机器锁登记跨章节的精确合同值：应用查询接入 `#/fixed_policies/application_query_boundary`、阻断条件与入口关系 `#/fixed_policies/gate_enforcement`、运行单元 `#/fixed_policies/deployment`、本机命令挂载配置 `#/fixed_policies/local_command_access`、文件 Secret `#/fixed_policies/secret_files`、一次性任务结果 `#/fixed_policies/task_result` 和备份恢复配置 `#/fixed_policies/recovery`。各入口按自身职责消费相应合同；`gate_enforcement` 由治理检查核对入口覆盖，不是通用运行解释器。

查询资源参数由 `agent_contracts.knowledge.query_request.KNOWLEDGE_QUERY_RESOURCE_POLICY_V1` 提供唯一运行值，治理检查核对其与机器锁等值；查询请求路径不解析机器锁。备份调度使用 `#/fixed_policies/recovery/scheduled_repository_operations`，Restic 小任务和大数据量任务分别使用 `#/fixed_policies/recovery/restic_task_resource_profiles/metadata` 与 `#/fixed_policies/recovery/restic_task_resource_profiles/bulk`。这些合同描述各入口所需能力，实际装配范围见本文开头的能力边界。本文解释用途、顺序和失败动作，不另建参数来源。

下表列出按对应用途形成的环境、制品与开发检查证据。开发评测绑定仅约束开发评测，不参与正式查询或版本启用。精确输入、状态、步骤、结果结构和失败码只读取 `candidate-lock.json#/derived_bindings`：

评测的身份读取由宿主按实际部署装配：正式应用复用原应用访问服务，工作台回读原操作账户。
子进程只通过本次运行的 Unix socket 读取当前身份、登记运行及保存单项观察，不挂载账户库或会话凭据。
宿主以原 stdin 生产者的内核 UID/GID、PID、启动时间和命名空间核对连接；连接不能选择其他操作、路径或命令。
查询 Secret 按 `secret_delivery` 交到既有受管 tmpfs 的单次目录，不改变原应用文件的 owner、ACL 或 inode。
退出关闭原连接、移除本次 socket 和临时 Secret，并由宿主核对实际进程和挂载清理。实际安装状态由受管安装记录及对应现场核验确认。

| 中文证据名称   | 环境或制品绑定标识（`binding_id`）       | 证明的事实                               |
|----------------|------------------------------------------|------------------------------------------|
| 内容安全规则   | `canonical-content-safety-rule-bundle`   | 固定规则已编译且可由导入构建任务读取     |
| 病毒特征库     | `clamav-signature-bundle`                | 官方签名有效且本次文件摘要、时间满足要求 |
| 解析工作器镜像 | `docling-worker-image-digest`            | 固定依赖、模型文件和镜像摘要一致         |
| 开发充分性阈值 | `first-release-sufficiency-thresholds`   | 开发样本校准，供开发评测读取             |
| 隔离恢复目标   | `isolated-recovery-target`               | 恢复位置与生产网络、卷和凭据隔离         |
| GPU 设备绑定   | `knowledge-gpu-uuid`                     | BDF、GPU UUID、驱动和容器工具链一致      |
| 本机命令启动器 | `knowledge-local-command-launcher`       | root 启动器、sudoers 和调用组实际生效    |
| 项目服务镜像   | `knowledge-project-service-image-digest` | 固定源码和依赖形成唯一镜像摘要           |
| 知识网络限制   | `knowledge-runtime-firewall`             | 固定网络流、默认拒绝和无宿主端口实际生效 |
| 知识数据卷     | `knowledge-volume-uuid`                  | 磁盘加密、文件系统、UUID 和容量一致      |
| 异机备份仓库   | `off-host-restic-sftp-repository`        | SFTP 主机、故障域、容量和主机密钥一致    |
| 时区数据库清单 | `tzdb-zone-inventory`                    | 固定时区文件摘要和允许时区清单一致       |

## 2. 唯一源码与测试布局

### 2.1 源码目录规则

知识数据、导入、构建及查询核心归 `src/knowledge_base/`；应用组合、会话与跨域评测归 `src/app/`；
共享模型适配器归 `src/model_gateway/providers/`。工作台的账户、上传账本和 HTTP 接口归
`src/business_workbench/`，页面源码位于 `frontend/`。运行组合由 `src/lyraflock_server/` 负责，
宿主安装和维护程序位于 `deploy/workbench_host/`。模块 README 维护各自职责，
生成导航提供实际文件清单，本规范不复制源码目录树。

账户授权的后台操作经原认证来源复核。工作台宿主 helper 用独立只读身份池读取原账号及其受理关联。人工发布子操作缺少直接账号关联时，知识控制角色先核对父发布、子操作和请求摘要，再读取原账号的当前权限交集。认证 broker 只交付最小主体与职责，内容 broker 保持空网络隔离，账号库连接与凭据留在工作台身份进程内。

共享知识核心使用受限数据库连接核对原操作。账户操作核对摘要、主体、组织、权限上限和当前职责，确定失权即终止采用，身份源或核验暂不可用时保留 `operation_authority_unavailable`。规则发布核对父发布、冻结的子操作、当前规则及原上传范围。导入角色仅核验导入操作，构建采用由控制角色核验。

`src/knowledge_base/` 是知识库活动实现根。Provider-neutral 原生模型轮次与执行核心位于 `src/agent_runtime/`；`src/model_gateway/native.py` 实现 `ModelPort`，并由 `src/model_gateway/providers/` 中的供应商适配器完成私有协议转换，Ollama 是其中的私有提供方。
生产组合根注入知识查询与原文端口，任务工具将实际读取结果投影为观察。
知识读取不可用时保留原因和未取得原文的限制，由同一任务模型决定后续动作；回答不能把缺失资料作为已读依据。

知识合同基线的唯一解析入口为 `adapters/filesystem/version_baseline.py`：从发布身份取得选定版本，
要求本机只读候选锁声明同一版本，再用摘要清单核对候选锁字节身份。宿主探针和启动器使用该解析器；
HTTP 管理入口受理构建时，从应用已挂载的两份只读原件核验兼容身份。控制容器读取同次 launcher
发布的只读运行记录，不因构建复用额外挂载原件；客户端不能提供版本或摘要。

一次性任务结果由 `application/control/producer_result_verification.py` 独立核验，通过端口读取身份与授权状态并重算结果，
不承担网络传输。治理检查核对机器入口的所属模块与说明路径，不按目录树、行数或路径出现次数判断实现是否重复。

| 目录                             | 唯一职责                                                                  | 禁止                                   |
|----------------------------------|---------------------------------------------------------------------------|----------------------------------------|
| `domain/`                        | 值对象、状态固定允许值和纯规则                                            | 数据库、网络和框架                     |
| `ports/`                         | 控制、目录、内容、检索、嵌入和会话端口                                    | 供应商对象                             |
| `application/build/`             | 固定读取已接受资料，形成证据单元并执行一次隔离向量索引构建                | 重新接受资料或修改来源治理字段         |
| `application/control/`           | 按固定顺序执行空间、操作、知识版本、删除、恢复和一次性任务结果核验        | 直接 SQL 或网络请求                    |
| `application/import_processing/` | 按固定顺序执行资料包领取、扫描、格式识别、解析、规范化和目录提交          | 索引构建、供应商调用或动态连接器       |
| `application/query/`             | 查询计划、授权、检索、查询返回对象与原来源重授权                          | 接受客户端空间或预算                   |
| `adapters/`                      | 实现知识库端口；承载 PostgreSQL、Qdrant、TEI、文件和会话协议              | 模型供应商实现或创造业务状态           |
| `workers/`                       | 一次性隔离进程入口；只调用固定应用用例并输出认证结果                      | 常驻服务、第二组合根或自定义业务状态机 |
| `cli/`                           | 固定命令解析和一次性执行                                                  | 监听端口或管理 HTTP                    |
| `composition.py`                 | 知识能力的公开组合入口                                                    | 按环境另选实现                         |
| `src/agent_runtime/ports.py`     | 中立模型端口 `ModelPort.generate_turn(ModelRequest) -> ModelTurn`         | 提供方 DTO 与传输字段                  |
| `src/agent_runtime/engine.py`    | `RuntimeEngine` 调用模型端口并推进原生消息、工具批次和任务状态            | 具体业务工具、授权实现或提供方协议     |
| `src/model_gateway/native.py`    | `NativeModelGateway` 将中立请求适配为原生工具提供方调用并返回 `ModelTurn` | 知识查询权限或业务任务状态             |
| `src/model_gateway/providers/`   | 模型供应商私有协议适配；Ollama 仅位于此处                                 | 知识业务规则或第二模型端口             |

具体适配器由对应能力的公开组合根注入：`knowledge_base.composition` 装配知识能力，
`app.composition` 管理应用与跨域评测所需的资源和权限客户端。应用层通过领域模型、共享合同与策略及应用端口编排用例；
领域和端口不得导入适配器，应用服务不得直接导入 `psycopg`、通用 HTTP 客户端或供应商客户端。
外部协议由对应端口的适配器实现；应用依赖 `ModelPort` 与 `RuntimeEngine` 的中立合同，`NativeModelGateway` 连接到同一受管 provider 生命周期，Ollama 只存在于私有适配器。

### 2.2 脚本与测试

离线评测入口为 `scripts/knowledge_base/evaluation/run_version_evaluation.py`。它作为一次性任务运行，不属于 `kbctl`；通过宿主保存观察，不直接写控制数据库、启用版本或访问生产消息及会话存储。运行结果仅证明本次绑定的制品、资料与环境。

测试按被测职责归属：知识能力与合同单测见[知识库测试说明](../../../../tests/unit/knowledge_base/README.md)，
跨层集成、安全和评测的覆盖边界见[测试分层](../../../../tests/README.md#行为与边界覆盖)。
宿主任务、应用会话、工作台及制品测试各由所属测试目录维护，不因使用知识资料而归入知识核心单测。

`scripts/docs/knowledge_base/` 及其合同治理测试独立于运行依赖；运行时代码不导入文档检查器或测试支撑。
测试命令、报告和验证选择由[脚本说明](../../../../scripts/README.md#本地验证脚本)与[测试说明](../../../../tests/README.md)维护。

<a id="runtime-dependency-chain"></a>

## 3. 运行依赖与验收边界

控制面以一个 PostgreSQL 建库基线保存空间、资料、知识版本、操作和删除义务。导入先完成不可变包接收、
扫描、解析与内容核验；构建为选定来源版本创建独立集合与写凭据，只有索引完整性校验通过才形成
`ready` 版本。资料处理顺序和资源上限由[导入与构建](import_and_build.md)拥有，命令与状态由
[控制面](control_plane.md)拥有。

构建不自动启动开发评测，也不修改活动知识版本。开发评测单独绑定已封存版本及已确认样本，
在知识控制库保存观察、评阅和结论；其质量结果不进入正式启用事务。
每个空间只有一个活动知识版本，启用新版本会停用原版本。活动版本收录范围、当前权利与材料访问均须在
查询和提交时重新核对；[评测规范](evaluation.md)说明评测身份，[查询与回答](query_and_answers.md)
说明授权、证据及回答提交。

应用会话与任务数据库使用独立 PostgreSQL，当前 Schema 身份由[发布身份源](../../../../release/current.json)登记。
正式查询使用活动空间版本，开发评测固定已封存候选版本；普通聊天、资料任务和评测共用任务受理、
补答与执行核心。隔离评测沿共用消息幂等、完成提交链路运行，并按当前权限读取已提交消息绑定的
原轮结果评分；该验证不能替代正式 HTTP、浏览器、外部身份源及部署恢复验收。
实际运行、部署和恢复证据按本文件第 8 节核对，
生产恢复声明另须满足[恢复规范](recovery.md)的异机故障域条件。

<a id="secret-role-and-one-shot-task"></a>

## 4. Linux 本机命令与定时任务

### 4.1 本机操作者规则

只有所属实例登记的 Unix 操作者组可以调用 root 所有且普通用户不可写的启动器。启动器从 sudo 取得 `caller_uid`，由操作记录承担命令审计。

| 项目     | 固定要求                                                                                    |
|----------|---------------------------------------------------------------------------------------------|
| 启动器   | `/usr/local/libexec/lyraflock-kb/kbctl-launch`，`root:root`，`0750`                         |
| sudoers  | `/etc/sudoers.d/lyraflock-kb-kbctl`，`root:root`，`0440`，固定 `env_reset` 和 `secure_path` |
| Unix 组  | 只有所属实例登记的操作者组；状态查询与状态变更使用同一组                                    |
| 调用身份 | 启动器直接记录 sudo 提供的 `caller_uid`                                                     |
| 请求来源 | 只接受固定 CLI 子命令和逐项类型校验参数                                                     |
| 请求构造 | 启动器在内存构造 RFC 8785 请求，再写入本次 tmpfs 的 root 所有只读单文件                     |
| 容器     | 每次命令启动一个 `kbctl` 容器；退出后删除请求文件、挂载和临时目录                           |
| 禁止     | 客户端文件输入、客户端路径挂载、附加环境变量、命令解释器文本、容器直启、管理 HTTP           |

### 4.2 命令唯一来源与执行边界

请求字段、命令名、每条命令的参数、状态变化、幂等和结果未知处理只读取[控制面命令合同](control_plane.md#controlled-local-command)与 `candidate-lock.json#/fixed_policies/local_command_access`。交付实现不得复制命令表或增加别名。`operation-status` 只读取 PostgreSQL 中的目标操作，不构造状态变更请求；其他外部命令由启动器从已经完成类型校验的 CLI 参数构造规范请求。

外部 `kbctl` 只连接 PostgreSQL 并只挂载控制数据库凭据。需要创建或删除集合、签发或撤销构建写凭据的操作先提交数据库任务，再由 `kb-qdrant-control-once` 使用单任务请求和 Qdrant 管理密钥执行；外部命令容器不能取得该密钥。

`kbctl` 的每次调用还只读挂载 `/run/lyraflock-kb/knowledge-service-endpoints.json`；宿主来源固定为同一 invocation 的 context 临时目录，文件为 `10031:10100`、`0440`、单链接普通文件，随 context 精确回收。其规范 JSON 仅含 `schema_version=1`、完整 `LauncherContextV1` 规范字节的 SHA-256 `launcher_context_digest` 和既有完整 `endpoints` 对象。宿主从仍有效的 `DeploymentPathsV1` 及实例资源登记选择端点方案和物理网络，容器在任何控制数据库连接前独立稳定读取并重绑上下文；文件缺失、换绑、自由地址或混合 profile 均拒绝。该声明唯一位于 `local_command_access/service_endpoints_binding`，由 `services/kbctl/service_endpoints_binding_ref` 引用，并进入已有 launcher 输入摘要；不扩展原上下文 wire 或业务参数。直接导入/构建、Qdrant 控制和 PostgreSQL 清理先核候选正式网络声明，再按同一部署端点解析实际容器地址与上游绑定；候选声明摘要与包含隔离根的实际解析输入摘要各按其定义核验。

### 4.3 固定内部任务与 systemd

#### 任务身份与调度

Qdrant 内部维护固定使用不可登录账号 `lyraflock_kb_maintenance`（UID `10034`、GID `10100`）作为调用身份，服务进程固定以无补充组的 `root:root` 运行。该任务的逻辑服务单元为 `/etc/systemd/system/lyraflock-kb-maintenance.service`，逻辑定时器单元为 `/etc/systemd/system/lyraflock-kb-maintenance.timer`；完整逻辑命令为 `/usr/local/libexec/lyraflock-kb/kbctl-launch internal run-due --task-set qdrant-control --reconcile-result-unknown`。删除、评测与访问变化发布各有独立的固定服务和计时器，由后台任务集合生成，不改变 Qdrant 的账号、UID/GID、命令、PID1/cgroup 与身份验证。权利到期扫描由固定访问变化发布入口调用既有数据库扫描；手动 `internal run-due --task-set deletion --reconcile-result-unknown` 与两项 `process-import-package`、`process-knowledge-version-build --operation-ref <operation_ref>` 由精确参数解析后走真实 `DIRECT_ROOT`，容器 context 保留 `caller_uid=0`；禁止 sudo operator 调用或伪装 `10034`。两项处理命令各自使用其固定 `--operation-ref` 参数。

安装器从后台任务集合生成服务与定时器，以实例登记的任务前缀产生物理单元名，直接发布到宿主
`/etc/systemd/system`。下表及上述命令中的名称和路径表示逻辑角色；实际 `ExecStart` 使用所属实例
`runtime_root/libexec` 下的启动器，单元同时绑定该实例的 target、运行目录准备单元与日志命名空间。
安装后执行 `daemon-reload`，加载与维护核验使用宿主 PID1 返回的实际 `FragmentPath`、完整单元配置、root 身份、
cgroup、无补充组及 `NoNewPrivileges`。私有挂载命名空间内存在同名文件不能证明宿主已调度该单元；实例归属不符时拒绝覆盖或接管。

| 中文任务        | 定时器                             | 固定入口                                                                      |
|-----------------|------------------------------------|-------------------------------------------------------------------------------|
| Qdrant 控制协调 | `lyraflock-kb-maintenance.timer`   | `kbctl internal run-due --task-set qdrant-control --reconcile-result-unknown` |
| 删除义务        | `lyraflock-kb-deletion.timer`      | `kbctl internal run-due --task-set deletion --reconcile-result-unknown`       |
| 独立评测        | `lyraflock-kb-evaluation.timer`    | `kbctl internal run-due --task-set evaluation --reconcile-result-unknown`     |
| 访问变化发布    | `lyraflock-kb-access-change.timer` | `kbctl internal access-change-publish-due`                                    |

四个定时器均使用 `OnActiveSec=1s`、`OnUnitInactiveSec=60s`、`AccuracySec=1s`、
`RandomizedDelaySec=0`；服务固定 `Type=oneshot`、`RemainAfterExit=no`。
启用定时器后先恢复一轮，后续巡检从对应服务结束重新计时；即时唤醒完成后也重置该恢复间隔。
不叠加整分钟日历触发，避免刚处理完队列又补跑空轮次并占用控制容器。主机或定时器重启通过首轮恢复
重新读取数据库待办，不依赖日历补跑记录；安装器和运行核验使用同一策略，原控制容器互斥保持不变。
评测计时器须通过校准核验才由受管 `start` 启用。禁止另加 cron、容器内循环、常驻守护进程或第三方调度器。

#### 领取与阶段观察

每轮先恢复宿主终态清理债务。对账及普通删除／Qdrant 任务在领取事务内先锁定数据库候选，
候选存在时才准备执行票据；空队列不解析新 producer 配置。删除票据先核共用宿主能力，
再按同一候选目标仅核所需的本地、PostgreSQL 或应用配置，全部检查通过后才领取；
实际创建前仍重新核选中配置。未使用分支的凭据、网络或应用绑定不成为本地清理的前置依赖。
未知结果仍阻断普通派发，原行锁、单次票据和控制容器互斥保持有效。

资源准备、领取前绑定检查、撤权、清理和对账阶段沿原安全日志记录
`operation_ref` 与 `task_ref`；`task_ref` 对应持久 outbox 引用。
阶段结束只说明该段调用返回，操作成功仍取决于数据库采用、凭据撤销、清理和最终核验。

#### 构建唤醒与资源退休

删除义务任务完成时，宿主在退休原清理收据前将关联构建操作的唤醒标记以新代次耐久写入同实例 root 私有 broker 状态目录，并在控制槽释放后启动对应的类型化构建单元。
删除 `run-due` 的恢复轮次在原控制容器退出后独立扫描到期标记，按到期时间和操作引用顺序最多唤醒 32 项；原删除任务失败也不阻断扫描。

新收据标记在下一轮即可补偿同名 systemd 启动任务合并，扫描后至少间隔 55 秒再试；构建处理器核对身份与授权快照仍在途时，经受认证 broker 将所见代次延后 10 分钟，避免恢复巡检空转。
随后完成的清理收据发布新代次并立即恢复下一轮补偿，旧反馈不得覆盖；反馈丢失时按短间隔继续重试。

只有回读数据库权威操作终态后，才通过 broker 确认并清除已见过的代次。标记只保存调度身份，不包含正文或凭据，也不提供业务成功证明。

Linux 唤醒事务从取得目录锁到退出复核始终持有同一目录 FD；generation 读取、目录扫描、原子发布、替换和确认都沿此句柄。等待锁期间或执行中发生目录换绑会失败，临时叶只在原目录中清理；外部唤醒在目录与部署复核通过后执行。

生产与隔离分支在任务恢复记录和已授权操作目录退休时，均沿稳定父目录 FD 删除、同步并复核原绑定；正常和异常退出都执行后验。固定运行根缺失属于完整性失败；恢复记录明确拥有的操作目录已不存在时，同步原父目录后可接续清理。owner 删除事实在同步和后验之前记录，后续失败继续传播。direct 任务在退休恢复 owner 前同步输入删除：移除整个操作目录时同步原 task-input 父目录一次，保留目录的回滚同步原目录中的叶删除；同步失败不得报告清理完成。输入、请求、结果及临时凭据目录按原记录接续，已采用任务的产出凭据保持下游持有和原清理权限。

采用后清理的响应丢失重试，须在固定运行根内证明原记录和操作目录均不存在，将同一父目录下的删除事实合并同步，再核对原容器及完整标签空态。固定根缺失、目录换绑或同步失败都不能报告清理完成；不存在的操作目录已经覆盖其内部 request 文件的空态，不另行打开已退休目录。

#### 内部命令权限

`kbctl` 的 `internal_maintenance` 配置只含一层 `intent_bindings`，由 `exact_registered_internal_command_code_fail_closed` 按已经解析的受信 `command_code` 选择下列唯一权限叶；容器、调用方或配置合并均不能混用叶。三叶只复用既有 PostgreSQL 控制连接与 `postgres_control_service_credentials`，全部 `read_write_mounts` 为空，任务来源固定为已提交的数据库到期事实。

| 权限叶                         | 唯一内部命令                      | 正文挂载                                                                          | 任务集合或职责                               |
|--------------------------------|-----------------------------------|-----------------------------------------------------------------------------------|----------------------------------------------|
| `run_due`                      | `run-due`                         | 无                                                                                | `qdrant-control`、`deletion` 或 `evaluation` |
| `import_processing`            | `process-import-package`          | 无                                                                                | 既有资料处理操作的完成处理                   |
| `knowledge_build_finalization` | `process-knowledge-version-build` | `/srv/lyraflock-kb/canonical` 与同 TEI 模型精确只读挂载；当前调用分词器绑定单文件 | 独立重分词和核验完整只读证据树后采用构建尝试 |

该收尾叶复用 `kb-tei` 已核同一模型修订的宿主源，只读目标等于唯一 `TokenizerRuntimeBindingV1.container_root`，不复制模型。root 从同一已核候选缓存解析绑定，在原 `/run/lyraflock-kb/kbctl-context/<invocation_ref>/` 写入固定 `build-finalization-tokenizer.json`，归属 `10031:10100`、权限 `0440`、单链接，容器固定只读目标为 `/run/lyraflock-kb/build-finalization-tokenizer.json`。文件只含模式版本、固定命令码、完整 `LauncherContextV1.canonical_bytes` 的 SHA-256 和同一分词器完整身份对象；容器独立回读整份上下文绑定，不能从工作器任务 DTO 伪造来源。只有精确构建收尾命令可同时取得该模型和小文件，其他维护叶均不得挂载；同 invocation 清理精确删除该文件。失败尝试的清理与幂等已成功回读不加载 tokenizer，只有成功候选的完整覆盖复核需要模型与运行库身份。

`run_due` 的 `allowed_task_codes` 由 `InternalDueTaskSetV1` 定义，调用授权与调度共用其任务映射。`deletion` 仅调度已有删除义务，不授予任意路径删除能力，也不把文件系统写挂载交给 `kbctl`。成功构建工作目录必须等待同次宿主 root 发布及运行所有权退休后才可清理；失败或结果未知沿已有删除义务处理。`evaluation` 只领取明确发起的独立开发评测任务，复用同一待办、原截止和未知结果对账。该任务通过独立 systemd 单元运行，避免长评测阻塞资料维护，队列与调度器仍共用。

#### 原操作的后续调度

外部执行或独立对账异常转为结果未知时，调度器与宿主交接边界保留有界的异常类型、代码位置和系统错误号。
这些诊断不包含异常正文、局部变量、请求载荷或凭据，也不参与成功判定；诊断丢失不能改写业务状态。

原操作的已提交数据库事实决定后续调度。行政、导入、构建及单次调度调用收集实际涉及的原操作，
在一个不超过 5 秒且受原调用观察可用预算约束的窗口内读取 `progress.task_types`。
确认的任务类型映射到对应固定维护服务；撤权或回收可能先只有 Qdrant 清理任务，
数据库采用清理结果后才产生访问发布任务，不能根据命令名称跳过这一步。
访问发布提示为 `none|required|unavailable`：阳性事实优先；全部观察成功且无访问发布任务为 none；
没有阳性事实而观察失败或预算耗尽为 unavailable。提示只描述该次调用涉及的操作，不代表全库待办空态。

控制容器将当前调用身份、原公开 stdout 与提示放入有界内部执行结果。宿主核验身份后先逐字写回公开 stdout，
stderr 保持原通道，再完成 broker 收尾、精确资源清理和控制槽释放，最后以
`systemctl --no-block start` 唤醒已核实际加载命令的固定服务。同轮同类型只唤醒一次；清理失败不唤醒。
构建工作器异步运行，可能在控制容器完成上述观察后才登记撤权任务。宿主仅在本次实际启动的原构建工作器
成功退出、规范证据发布与精确清理全部完成后，补充该操作的完成通知；释放控制槽后唤醒既有 Qdrant
维护服务，由原调度器重新查询、领取和核验数据库待办。该通知不进入控制容器输出协议，不授权额外任务，
不证明撤权完成或业务成功；未派发工作器的收尾回读不重复生成通知，失败仍由原持久待办和计时器恢复。
只读、迁移和访问发布自身不生成发布跟随。观察或唤醒失败输出安全警告，保留原业务结果和退出码；
各分钟 timer 处理遗失提示、启动合并、并发待办和后续恢复，不同步嵌套执行另一轮 CLI。

#### 访问变化发布与删除维护

发布任务只把原始十字段规范记录作为单个只读文件交给 `kb-access-change-publish-once`，摘要等于原 outbox `payload_digest`，不在记录内添加摘要字段。项目镜像中的 Python 包装器使用既有锁定 Restic 组件导出的 `/opt/lyraflock-kb/runtime-tools/restic` 和 `/usr/local/libexec/lyraflock-kb/ssh-restic-v1`，后者显式使用同组件 musl 与私有动态库；工作器不安装工具或回退到宿主命令。项目镜像为既有 Restic 任务 UID `10024`、`10025`、`10027` 登记固定本地用户和同号组，使 OpenSSH 能解析有效 UID；账户使用 `nologin` 与 `/nonexistent` 且不创建主目录，这不改变远端 SFTP 账户或任务权限。资源仍取既有 `metadata` 配置：UID/GID `10027:10027`、2 CPU、4 GiB、1 GiB 私有 `/tmp`、宿主可用内存至少 12 GiB。producer 业务截止为原领取时刻加 900 秒与原配置截止的较早者，300 秒清理余量不得用于发布；独立观察者另有有界只读期限。

该任务经 `knowledge_backup` 用 Restic 加密写入绑定 SFTP，并重新列举完整快照 ID、解密和逐字节核对；只有独立回读通过后才在 PostgreSQL 最终提交业务变化、`access_revision` 和 `access_change`。`space_ref + access_revision` 是远端幂等键，存在同键不同字节或多个快照时拒绝覆盖；恢复时缺号或内容不一致只能进入 `verification_only`。结果未知时沿[控制面独立回读分支](control_plane.md#operation-and-access-change)处理，不能重新上传碰运气。

SFTP 端点只由 root 所有、`0444` 的 `/etc/lyraflock-kb/sftp-binding.json` 固定，隔离环境按同一批准根映射至 `config/lyraflock-kb/sftp-binding.json`。固定 schema 为 `2`，字段为 `schema_version`、`network_plan`、`backup_network`、`backup_subnet`、`remote_host`、`remote_ip`、`port`、`host_key_sha256_fingerprint` 以及原三账户与两仓库字段；端口只能为 22，账户机器码就是实际远端账户名。独立 `sftp_known_hosts` 保持原 `0444` 公钥权限，严格绑定同一 host/IP 和 Ed25519 公钥；两个私有凭据保持 `0400`，任务结束精确移除副本。环境地址不能通过命令或环境变量覆盖。备份网络使用安装显式登记的独立私有 `/24` 子网，与该实例核心三张网不得重叠；访问发布固定使用 `.5`，远端主机由完整 IP 和公钥绑定。`network_plan` 必须逐字段匹配所属知识实例；同宿主验证不能满足 `RECOVERY-OFFHOST-01`、正式卷或 RPO/RTO 验收。

内部任务只读取数据库中已经生效的事实：

- `rights-expiry`：处理已到期来源权利；
- `deletion`：处理删除义务和应用 PostgreSQL 删除待办；
- `evaluation-retention`：删除到期评测内容，最长保留 30 日；
- `reconcile-result-unknown`：对账原操作，不创建第二个管理意图。

应用 PostgreSQL 维护必须在待办产生后 60 秒内启动；单次在线执行窗口最长 5 分钟，沿原领取的双时钟截止完成。

### 4.4 宿主时间就绪

宿主的墙钟显示时区不决定业务时刻。部署运维须核对宿主绝对时钟同步；受管进程显式使用
`TZ=UTC`，PostgreSQL 会话固定 `TimeZone=UTC`，持久记录和接口使用带时区的 UTC 时刻。
项目的人读时间和工作台使用期限输入固定使用 `Asia/Shanghai`；转换后的期限按 UTC 绝对时刻比较。
资料记录自身的 `business_timezone` 仍取资料确认值，不由工作台显示时区覆盖。
运行期限使用单调时钟或 Linux `CLOCK_BOOTTIME`，不能因宿主墙钟显示时区变化而延长。
时间来源不可用时，各读取、提交与任务入口按自身的时间校验合同失败关闭；不另设时区门禁或证明对象。

<a id="container-network-and-volume-contract"></a>

## 5. 容器、网络、资源与凭据

### 5.1 制品来源

部署只从 `candidate-lock.json` 的 `components`、`derived_bindings` 和 `fixed_policies.deployment` 解析制品。本文不复制组件版本、OCI 摘要、模型文件摘要或传递依赖。`latest`、版本范围、标签覆盖、运行时下载、现场编译和同类替换全部禁止。

项目镜像、解析工作器镜像、内容安全规则、病毒特征库、GPU UUID、卷 UUID 和异机 SFTP 绑定未实际形成时，使用它们的运行单元保持关闭。

这些校验值各自对应真实风险：制品 SHA 用来确认实际运行字节就是锁定制品；ClamAV 官方签名和固定版本特征库文件 SHA 用来确认扫描规则来源有效且未被替换，单次扫描记录另按其有效期复核；SFTP 主机密钥用来阻止备份被发送到冒充主机；每次构建的受限写凭据只允许写该次独立集合，并在结束时撤销。它们不得替换为人工确认记录。

<a id="asset-preparation-and-publication"></a>

#### 离线资产准备与分发

`fixed_policies.supply_chain.asset_preparation` 固定知识库的离线、原件资格与隔离边界；通用命令、目录和分发实现由[资产工具](../../../../scripts/README.md#离线资产准备与私有分发)维护。唯一命令入口为 `python -B -m scripts.assets`，`prepare` 默认离线，按可重复的 `--module` 选择用途及其最小依赖闭包。

`--online` 只允许访问所选私有 GitHub Release 与关联 GHCR；只有维护者显式使用 `prepare --allow-download`，才允许按原锁定来源补齐缺件。构建、导入、查询和评测运行阶段均不下载。当前目标、显式来源或摘要命名对象与其声明身份不符时必须独立报错，不得当作缺件自动覆盖或联网替换；旧组中未承诺当前身份的普通文件仅作位置提示，按[逐文件复用规则](#isolated-integration-deployment)核对，不因同名旧内容不同就认定损坏。ClamAV 引擎和特征库作为锁定资产准备，扫描只消费已核验版本；更新与扫描边界见[受控导入](import_and_build.md#controlled-immutable-import)。

#### 发布顺序与输出身份

Git 保留源锁、分发策略与构建规则。发布从干净的精确源码提交 `S` 开始，产品版本只在[发布身份](../../../../release/current.json)声明。产品 tag、Release、标准包与资源引用由[统一发行流程](../../../../release/README.md)生成：冻结完整输入和草稿意图后上传、回读，正式发布后只读复核，不追加或替换官方内容。

普通文件组把原文件直接作为 OCI blob 层传输，未变化的内容按摘要复用；传输 manifest 只描述文件位置与层的对应关系，接收资格仍由原锁、原快照及其全部成员独立确定。原生项目镜像保持原 OCI 图，不重新封装镜像层。索引绑定 `S`、组内输入身份和真实制品摘要；输出摘要不回写 Git，避免源码提交依赖自身构建结果。索引不保存 `verified: true` 或旧验收决定，也不替代项目构建输入清单、OCI 平台身份或知识合同基线。

源码发布从受控 GitHub `origin` 解析仓库，固定产品索引提供离线消费的仓库与源码身份；显式仓库参数必须与所选来源一致。GHCR 为关联的 `ghcr.io/<owner>/<name>-assets`，仓库与包均保持私有，不建立第二套独立托管配置，也不因授权失败转为公开。

#### 依赖复用与项目源码绑定

源码消费默认选择自身发布身份声明的产品 Release；标准包消费随包冻结需求及固定产品索引。显式发行同样采用规范产品标签，不搜索最近标签。仅组内语义输入完全一致时复用依赖组；所选发行缺件或输入不匹配就失败，不继续查找更早发行。

本地旧组的单文件可以按当前锁定摘要作为准备来源，但不继承旧组身份、许可或已通过结论，也不改变发行选择。项目镜像必须精确绑定所选输入的源码 `S`，不能以依赖可复用推导项目镜像也可复用。Linux `amd64` 承担运行，Windows `amd64` 仅承担开发资产；平台无关模型和资料只保存一份原字节。隔离运行根由[部署映射](#isolated-integration-deployment)固定，生成模型不迁移、不上传。

#### 首次准备与凭据

资产分派只加载 Python 标准库，源码身份操作按需使用 Git；标准包使用随包管理运行时及冻结输入。首次网络传输从所选 Release 取得供应链锁声明的 ORAS 原归档，按原摘要核验后获取其余固定摘要制品。Docker、GPU 驱动与系统库按实际运行功能检查，不作为静态资源清单的共同前提，也不由资产包冒充安装证明。

凭据使用本机现有 gh/git 凭据能力或受控环境令牌，下载要求 `read:packages`，发布要求 `write:packages`；不得把凭据写入命令参数、索引或 Git。

#### 使用时复核

每次使用仍核对文件身份、大小和锁定摘要。资产可复用不表示扫描、环境绑定、访问判定或评测结论可以复用，也不授予跨空间内容访问。宿主挂载来源改变后，必须按实际新路径重新形成安装绑定和时效证明；旧根下的通过记录不能继续使用。

### 5.2 运行单元与资源矩阵

下表的 `backend` 行描述容器形态的应用后端。原生安装的服务身份与装配见[工作台组合](../../../../src/lyraflock_server/README.md#入口与资源归属)。
知识任务容器遵守下表相应的资源与协议约束。宿主运行位置与证据适用环境按[隔离验证部署映射](#isolated-integration-deployment)在启动前固定。

正式 Compose 后端的 `start.py` 与原生入口均显式使用 `workers=1`，外部 `WEB_CONCURRENCY`
不会改变单进程装配。
每个应用生命周期只创建一个 `RuntimeApplicationContainer`；启用知识能力时，生产组合根装配一个
`KnowledgeQueryServiceV1` 及其查询核心。原生安装使用该运行容器。受管发布候选和离线评测会话
各自创建查询核心，其准入计数相互独立；[查询配额](query_and_answers.md#38-并发队列与查询预算)
只限制相应核心的查询、重授权及离线 Gold 准备，不代表 HTTP 连接数、全部任务数或同库总读取并发。

每个知识实例最多同时处理两个独立导入包，每包持有自己的租约。构建另有一个名额，处于 `running/revoking` 的尝试持续占用，直至完成撤权及所需清理。

**宿主调度。** 上传父容器各占一个导入控制地址，直至退出。上传和构建只接续能核实宿主父进程仍存活的直接工作器。权限到期扫描先取 `outbox-slot` 排他锁，再从两个导入地址取任一空位。Qdrant 维护也取待办锁，使用专属维护地址。两类维护容器仅用控制数据库角色。没有可用地址时释放待办锁和宿主共享锁，下轮重新领取。取得地址后，待办锁持有至普通任务生产者退出，宿主共享锁持有至容器清理。

主控制地址可与维护地址并行，负责构建初始化和发布收尾。备份、数据库迁移和实际删除持有宿主独占锁，PostgreSQL 删除在独占期间使用维护地址。

**构建准备。** 同一准备任务创建本次尝试的集合、核对索引并签发限定范围的写凭据。独立观察者回读集合结构、凭据标记与访问探测结果，控制面核实准备回执后才交给构建工作器。集合已创建而签发结果未知时保留未知状态。已登记的分步任务按原回执对账。

**构建收尾。** 写凭据签发或正常撤销已被领取时会提前唤醒同一构建。处理器可短暂等待签发结果，正常撤权的负向探针获采用后也可在同一时限内等待工作区与凭据退役。每次检查均结束事务。父容器退出后，宿主仅移除已封存尝试的空目录，并重新核实原进程、容器和两个固定目录均已消失。控制服务据此在领取事务内完成同一构建尚未领取的退役义务，回执绑定 `adopted_build_retirement`、原撤权待办、目标待办与实际回读结果。有残留文件或义务已被领取时，由删除服务完成清理。

每份文件的父工作保留独立容器。启动器在取得密封输入后核对本操作的恢复账本、完整容器 ID 记录、父子容器和运行目录。导入重试还须证明上次操作已退出。构建按尝试独占新建的暂存目录，先确认没有容器占用该挂载目标。空间 CAS 依据内容摘要发布，允许同空间的不同文件并行写入。相关资源已有占用或无法证明状态时，当前任务等待核对。

宿主的周期性独占维护负责检查其他操作的账本和容器，仅在确认原 owner 已退出、容器身份与账本一致后回收。Qdrant 控制可与导入并行，在启动时对账 outbox。文件启动和 Qdrant 控制均无需读取其他导入容器的状态。

这些数据库约束与进程内查询配额、下表宿主资源限制各自生效，进程退出或页面取消不构成释放构建槽的证明。

| 中文运行单元          | 机器名                                 | 生命周期           | 处理器 CPU | 内存     | 数值用户      | 网络                       | 唯一职责                                             |
|-----------------------|----------------------------------------|--------------------|-----------:|---------:|---------------|----------------------------|------------------------------------------------------|
| 容器应用后端          | `backend`                              | 常驻既有服务       |          2 |    4 GiB | `10001:10001` | 数据网、嵌入网             | 查询、授权、证据和最终提交                           |
| Qdrant                | `kb-qdrant`                            | 常驻容器           |          3 |   12 GiB | `1000:1000`   | 数据网                     | 集合和检索                                           |
| 导入构建工作器        | `kb-import-build-worker`               | 每操作一次         |          2 |    4 GiB | `10020:10020` | 数据网、嵌入网             | 每包导入父任务或每次构建                             |
| PostgreSQL            | `kb-postgres`                          | 常驻容器           |          1 |    4 GiB | `999:999`     | 数据网                     | 控制与目录数据库                                     |
| 嵌入服务              | `kb-tei`                               | 常驻容器           |          2 |    8 GiB | `1000:1000`   | 嵌入网                     | 固定模型嵌入；GPU 2.5 GiB                            |
| 内容子任务代理        | `kb-content-task-broker-once`          | 每导入操作一次     |          — |        — | `0:0`         | 无                         | 认证 launcher 内的宿主子进程；只启动并清理固定子任务 |
| 解析任务              | `kb-parser-once`                       | 每个解析动作一次   |          2 |    8 GiB | `10021:10021` | 无                         | Docling 或 PDF 结构检查；tmpfs 2 GiB                 |
| 阶段扫描引擎          | `kb-clamav-raw`、`kb-clamav-canonical` | 每实例各常驻一个   |       各 2 | 各 4 GiB | `10022:10022` | 无                         | 分别执行原件、规范正文扫描                           |
| 扫描客户端            | `kb-clamav-once`                       | 每道扫描一次       |          2 |    4 GiB | `10022:10022` | 无                         | 通过阶段套接字传入文件描述符，tmpfs 1 GiB            |
| 本机命令任务          | `kbctl`                                | 每命令一次         |          1 |    1 GiB | `10031:10100` | 数据网                     | 按已解析命令计算期限，覆盖实际任务与收尾             |
| Qdrant 控制任务       | `kb-qdrant-control-once`               | 每外部任务一次     |          1 |    1 GiB | `10033:10100` | 数据网 `.81`               | 单独执行集合和构建凭据操作                           |
| 开发评测任务          | `kb-release-evaluation-once`           | 每运行一次         |          2 |    4 GiB | `10030:10100` | 数据网、嵌入网、应用模型网 | 知识版本开发评测；最长 21,600 秒                     |
| PostgreSQL 首次初始化 | `kb-postgres-init-once`                | 每个空数据目录一次 |          1 |    4 GiB | `999:999`     | 无                         | 初始化数据目录、数据库和固定登录角色；最长 3,600 秒  |
| PostgreSQL 备份       | `kb-postgres-backup-once`              | 每备份一次         |          1 |    2 GiB | `999:999`     | 数据网 `.60`               | 物理基线；最长 7,200 秒                              |
| Qdrant 快照           | `kb-qdrant-snapshot-once`              | 每备份一次         |          1 |    2 GiB | `10023:10023` | 数据网 `.61`               | 只读快照；最长 7,200 秒                              |
| 异机备份              | `kb-backup-once`                       | 每备份一次         |          4 |   32 GiB | `10024:10024` | 备份网 `.2`                | Restic 写 SFTP；最长 14,400 秒                       |
| Restic 取回           | `kb-restic-restore-once`               | 每恢复一次         |          4 |   32 GiB | `10025:10025` | 备份网 `.3`                | Restic 只取回；最长 14,400 秒                        |
| 备份到期删除          | `kb-backup-retention-once`             | 每次到期处理       |          2 |    4 GiB | `10024:10024` | 备份网 `.4`                | Restic 到期删除；最长 7,200 秒                       |
| 访问变化异机发布      | `kb-access-change-publish-once`        | 每次访问收紧       |          2 |    4 GiB | `10027:10027` | 备份网 `.5`                | 加密写入、解密回读后允许本地最终提交                 |
| PostgreSQL 恢复验证   | `kb-postgres-restore-verify-once`      | 每恢复一次         |          1 |    4 GiB | `999:999`     | 恢复网 `.2`                | 隔离数据库验证；最长 3,600 秒                        |
| Qdrant 恢复验证       | `kb-qdrant-restore-verify-once`        | 每恢复一次         |          3 |   12 GiB | `1000:1000`   | 恢复网 `.3`                | 隔离集合验证；最长 3,600 秒                          |
| 恢复完整性验证        | `kb-recovery-verify-once`              | 每恢复一次         |          2 |    4 GiB | `10032:10100` | 恢复网 `.4`                | 访问变化、删除和防复活验证；最长 3,600 秒            |

本机命令任务的期限由同一份解析计划推导。导入和构建分别覆盖原业务期限及 300 秒收尾；
维护批次覆盖其领取窗口、末次任务及独立观察收尾。Docker 执行器接受该计划的显式正整数预算并有界等待。
这不延长身份认证的入场有效期，也不改变每项业务任务的既有期限。

空数据库只能按以下顺序初始化：

1. 确认 PostgreSQL 数据目录为空且不存在 `global/pg_control`，并准备机器锁登记的五个登录角色凭据文件；
2. 以 `999:999`、`network=none` 运行一次 `kb-postgres-init-once`，启用数据校验和，创建 `knowledge_base`、固定角色及所有者切换权限；任务在本次 tmpfs 中生成并使用 `postgres_bootstrap_superuser_password`，在 PostgreSQL 加入数据网前销毁该文件并证明不存在；
3. 启动 `kb-postgres` 后，安装器在锁定 `project-service` 镜像中运行 `database-install` 一次性作业，通过 `apply_catalog_schema` 安装当前基线；作业只挂载迁移凭据与安装程序，不取得控制服务凭据；
4. 基线安装完成后，重复核对应返回无变更；角色最小权限和 Schema 版本检查通过，才允许后端、资料导入和查询任务连接数据库。非空目录不得再次运行初始化任务。

一次性容器任务统一 `init=true`、`restart=no`、只读根文件系统、删除全部 Linux 内核特权能力（capability）、`no-new-privileges`、无宿主端口、无容器引擎套接字。launcher 内的宿主 `kb-content-task-broker-once` 不是容器任务；它只按本节固定子任务配置使用宿主 Docker socket，不能把该能力转交父容器。临时盘固定 `0700`、`nodev,noexec,nosuid`。任何退出清理无法证明都失败关闭。

一次性外部任务通过宿主临时文件 `/run/lyraflock-kb/task-result/<outbox_ref>/result.json` 交付结果。这是唯一结果通道。

- **挂载与写入。** 任务结果目录单独挂载到容器 `/run/lyraflock-kb/task-result`，只接受所选结果记录，禁止父目录覆盖和嵌套挂载。输入、观察请求与凭据分别使用兄弟路径。评测结果由宿主接收发布，评测容器不挂载结果目录。
- **结果格式。** 文件使用 `OneShotTaskResultV1` 公共外层，字段由 `candidate-lock.json#/fixed_policies/task_result` 中所选 profile 确定。全部任务共用 `KnowledgeContractBaselineV1` 的只读结果对应关系，来源路径和摘要算法在该基线统一维护。
- **核验与清理。** 任务结果由控制面落库，任务本身不得写数据库。控制面使用同一解析器和所选 profile 独立回读并验证真实结果。进程退出码、工作器声明和第三方传值均不足以确认成功。`record_digest` 只用于检查字节变化，无法证明签名或批准。任务结束且结果入库后，须删除整个 `<outbox_ref>` 临时目录。

### 5.3 允许的网络和连接

安装资源与查询绑定只执行 schema `3`。`instance_resources.network_plan` 是唯一运行地址真源，完整登记
`data_subnet`、`embedding_subnet`、`application_subnet` 和可选 `postgres_admin_port`。三个网段必须是
RFC1918 私有 IPv4 `/24`，两两不重叠；角色仍使用本节固定末段偏移。每个实例使用独立物理网络名、
运行根、systemd 单元、操作者组和凭据。安装前读取 Docker 网络与宿主路由，其他实例或物理网段占用即拒绝。
不同实例不能通过仅换网络名称而复用同一网段。

下表及机器锁中的数值地址是角色拓扑参考模板，安装器、任务解析器、HBA 和查询附件必须统一投影到
完整安装计划。`production`、`remote_integration` 只可在输入准备阶段转换为显式计划；运行记录不保存
`endpoint_profile`，不允许双字段优先级。
配置与凭据的插件刷新不修改 KB 网络；改变网段需要建立新的独立知识实例。

每个知识实例分别登记数据网、嵌入网和应用模型出网三张核心网络；正式应用 Compose/候选网络另由部署控制面管理。
备份出网和每次恢复临时网按其功能另行登记，各实例使用独立网络。
`postgres_admin_port` 为 null 时不开放宿主管理来源；配置端口时仅绑定 `127.0.0.1`，并向数据网网关的精确
`/32` 赋予原管理角色。工作台安装声明中的数据库代理端口必须与它一致。


| 中文网络   | 机器名                | 子网            | 网关         | 固定成员                                                                                                                                                                                                 |
|------------|-----------------------|-----------------|--------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 知识数据网 | `knowledge_data`      | `172.30.1.0/24` | `172.30.1.1` | 后端 `.20`、Qdrant `.30`、索引构建 `.40`、导入工作器 `.41/.42`、PostgreSQL `.50`、PG 备份 `.60`、Qdrant 快照 `.61`、评测 `.70`、`kbctl` `.80`、导入与权限到期扫描的控制容器 `.83/.84`、Qdrant 控制 `.81` |
| 知识嵌入网 | `knowledge_embedding` | `172.30.2.0/24` | `172.30.2.1` | 后端 `.20`、TEI `.30`、索引构建 `.40`、评测 `.50`                                                                                                                                                        |
| 知识备份网 | `knowledge_backup`    | `172.30.3.0/29` | `172.30.3.1` | 备份 `.2`、取回 `.3`、到期删除 `.4`、访问变化发布 `.5`                                                                                                                                                   |
| 恢复临时网 | `knowledge_restore`   | `172.30.4.0/29` | `172.30.4.1` | PG 验证 `.2`、Qdrant 验证 `.3`、完整性验证 `.4`                                                                                                                                                          |

本表中的备份网只在备份功能启用时配置。`knowledge_restore` 只属于一次恢复，结束后必须删除。表中的后端 `.20` 是正式容器地址；隔离发布候选在数据网和嵌入网使用 `.21`，只取得查询权限。候选不接管知识基础设施，PostgreSQL 对 `.21` 只允许 `kb_query_reader`。原生工作台应用由安装投影取得固定知识端点，不占用这两个容器地址。评测模型出网使用所属 `application_network` 及安装计划应用网的 `.70`；端点、协议和出站许可由当前任务 provider 配置编译，Gateway 不加入知识网络。

| 来源                                                 | 目标                             | 协议                 | 允许用途                                                                                        |
|------------------------------------------------------|----------------------------------|----------------------|-------------------------------------------------------------------------------------------------|
| 数据网 `.20/.21/.40/.41/.42/.60/.70/.80/.82/.83/.84` | PostgreSQL `.50:5432`            | TCP + SCRAM-SHA-256  | 后端查询使用 `.20` 或候选 `.21`，仅 `kb_query_reader`；其余来源按导入、备份、评测和控制角色访问 |
| 数据网 `.20/.21/.40/.61/.70/.81`                     | Qdrant `.30:6333`                | 内部 HTTP + 各自凭据 | 后端 `.20/.21` 只读查询；其余来源按构建、快照、评测或受控管理访问                               |
| 嵌入网 `.20/.21/.40/.50`                             | TEI `.30:80`                     | 内部 HTTP            | 后端 `.20/.21` 查询嵌入；其余来源为文档或评测嵌入                                               |
| 应用模型网 `.70`                                     | 当前任务 provider 编译计划的端点 | 计划声明的协议与路径 | 知识评测的模型调用，出站范围由同一提供方配置派生                                                |
| 备份网 `.2/.3/.4/.5`                                 | 已绑定 SFTP 主机 `:22`           | SFTP                 | 备份、取回、到期删除或访问变化发布                                                              |
| 恢复网 `.4`                                          | 恢复网 `.2:5432`、`.3:6333`      | 内部 TCP/HTTP        | 只读恢复完整性验证                                                                              |

未登记的东西向和出站流量默认拒绝。知识数据网、嵌入网和恢复临时网不提供自由出站；应用模型通道与备份网保留到已登记模型端点或 SFTP 主机所需的路由，并由固定流量规则限制。知识服务不增加公网宿主端口；显式数据库管理代理仅监听回环地址。同宿主 root 和容器管理权限属于当前信任边界。不得通过运行参数增添网络附件或跨主机服务连接来改变角色规则；异机备份使用 SFTP 主机密钥固定。

### 5.4 数据库和服务凭据

| 中文运行单元   | 机器名                                                                                            | PostgreSQL 数据库凭据                                                                                       | Qdrant 检索凭据                        | 其他文件 Secret                                                                                                                                 |
|----------------|---------------------------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------|----------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------|
| 应用后端       | `backend`                                                                                         | `kb_query_reader`                                                                                           | `read_only_api_key`                    | 日常模型凭据由应用模型配置独立装配                                                                                                              |
| 导入构建工作器 | `kb-import-build-worker`                                                                          | `kb_import_build_service`                                                                                   | 当前尝试唯一 JWT                       | 无                                                                                                                                              |
| 本机命令任务   | `kbctl`                                                                                           | 外部命令使用 `kb_control_service`；`kbctl internal database-migrate` 只使用 `postgres_migrator_credentials` | 无                                     | 两种挂载配置互斥；外部命令不得取得迁移凭据                                                                                                      |
| 数据库初始化   | `kb-postgres-init-once`                                                                           | 读取五个固定登录角色凭据文件以创建对应角色                                                                  | 无                                     | 本次 tmpfs 中的 `postgres_bootstrap_superuser_password` 必须在数据库联网前销毁                                                                  |
| Qdrant 控制    | `kb-qdrant-control-once`                                                                          | 无                                                                                                          | `qdrant_management_api_key`            | 只接受一个已提交外部任务的只读请求文件                                                                                                          |
| 开发评测任务   | `kb-release-evaluation-once`                                                                      | `kb_query_reader`                                                                                           | 只读 API key                           | 无                                                                                                                                              |
| 数据库备份     | `kb-postgres-backup-once`                                                                         | `kb_backup_reader`                                                                                          | 无                                     | 无                                                                                                                                              |
| 检索快照       | `kb-qdrant-snapshot-once`                                                                         | 无                                                                                                          | 操作期 HS256 JWT `qdrant_snapshot_jwt` | 由 `kb-qdrant-control-once` 按备份集合生成；结束、超时或取消时销毁                                                                              |
| 异机备份       | `kb-backup-once`                                                                                  | 无                                                                                                          | 无                                     | `backup_restic_repository_password`、`backup_sftp_private_key`、`sftp_known_hosts`                                                              |
| 备份到期删除   | `kb-backup-retention-once`                                                                        | 无                                                                                                          | 无                                     | 与异机备份共享 `backup_restic_repository_password`、`backup_sftp_private_key`、`sftp_known_hosts`                                               |
| 备份取回       | `kb-restic-restore-once`                                                                          | 无                                                                                                          | 无                                     | `restore_access_change_restic_repository_password`、`restore_backup_restic_repository_password`、`restore_sftp_private_key`、`sftp_known_hosts` |
| 访问变化发布   | `kb-access-change-publish-once`                                                                   | 无                                                                                                          | 无                                     | `access_change_restic_repository_password`、`access_change_sftp_private_key`、`sftp_known_hosts`                                                |
| 恢复验证       | `kb-postgres-restore-verify-once`<br>`kb-qdrant-restore-verify-once`<br>`kb-recovery-verify-once` | 隔离验证凭据                                                                                                | 隔离验证 API key                       | 不得取得生产服务凭据                                                                                                                            |

数据库所有者角色不可登录；`kb_backup_reader` 只有复制协议权限且没有表读取权；应用后端只有控制面登记的安全屏障数据库视图和受控读取函数，不能执行控制写。文档目录沿同一查询空间和 RLS 返回文件身份及原解析覆盖声明，不授予基础表读取。完整角色属性、对象级 `GRANT/EXECUTE` 和 RLS 矩阵只读取机器锁。凭据只从只读单文件 Secret 注入，禁止环境变量和命令参数。每个文件只允许目标 UID/GID 读取；任务结束后临时明文归零。远端只设三种身份：`kb_access_change_repository_writer` 可读写 `/repositories/access-change`；`kb_backup_maintenance_full_repository_mutate` 可对 `/repositories/backup` 执行 Restic 备份、`forget`、`prune` 所需的完整读写、删除和锁操作，备份与到期任务共享这一组凭据；`kb_restore_read_only` 只读两个仓库。访问变化写入者与备份维护者各使用自己的 SFTP 私钥和仓库密码；恢复读取者使用独立私钥及两个只读仓库密码。跨身份私钥、跨仓库密码禁止复用；`sftp_known_hosts` 是同一远端主机的公开身份固定信息，可以共享。

每次构建尝试使用新集合、新 `writer_credential_ref` 和新 JWT。凭据只授权该集合，硬截止固定为
`started_at + 24 小时`，JWT `exp` 固定再提前 30 秒。构建最长 20 小时，心跳续租间隔不得小于
30 秒；续租核验时，两次心跳间隔达到 300 秒、达到运行上限或凭据截止都会进入 `revoking`。

取消和失败沿原构建尝试处理撤权与清理，实际凭据停用及对应清理核验完成后才记录尝试终态。
空间关闭按空间级删除义务汇总，在这些义务完成并通过核验后记录空间 `closed`；它不等同于取消原构建尝试。
正常构建完成时先停止写入、登记撤权任务并关闭客户端；登记任务不证明凭据已停用，后续工作器实际撤权、
负向验证及清理证明均被核验后，才允许封存成功。导入构建进程、
Qdrant 或宿主重启后，维护者通过 `build_attempt.cancel.v1` 取消原 `running` 尝试，确认撤权和清理完成后
才能建立新尝试。撤权探针凭据归属由数据库从原构建登记解析，不取取消操作编号。不得恢复旧任务或给旧
尝试重新签发 JWT；等待令牌自然过期不能替代停用。状态及恢复顺序见
[构建与自动校验](control_plane.md#构建与自动校验)。

### 5.5 容器通用约束

所有知识容器必须使用锁定制品、数值 UID/GID、只读根文件系统和最小挂载；禁止特权模式、宿主 PID/IPC、额外 Linux 内核特权能力、未登记卷、未列设备、未列环境变量和递归共享挂载。PostgreSQL 的 PGDATA 只使用精确 bind；镜像声明的父目录卷仅在符合冻结安装 profile、且仍属于原容器时保留，不允许额外匿名卷。解析与扫描任务固定 `network=none`，只接收单对象只读句柄。

导入父工作器固定为 `10020:10020`，不得挂载 Docker socket。root launcher 从已通过 `knowledge-local-command-launcher` 现场记录的同一隔离 zipapp 直接启动 `kb-content-task-broker-once` 子进程；入口固定为 `knowledge_base.workers.content_task_broker_once:run_broker_v1`，不得指向宿主 virtualenv、另一个脚本或项目服务镜像。它是 `operation_scoped_host_process_codes` 中唯一的宿主进程，不属于使用 `one_shot_container_from_locked_image` 的 `operation_scoped_service_codes`。代理运行在新建的空网络命名空间内，loopback 保持关闭，地址和路由清单均为空；它独占宿主 Docker socket 且只能使用锁定的 ClamAV/Docling profile。

launcher 在启动代理前读取一次 `CLOCK_BOOTTIME`，按锁内父操作时限计算唯一截止值，把操作引用、规范 uint64 十进制文本编码的开始值与截止值及 Schema 的同一 RFC 8785 对象写入代理继承的 sealed memfd 及 root 创建的 `operation-identity.json`，两份字节与摘要必须相同；父容器只读挂载该精确文件，launcher 负责到期停止两者。生产选择既有 `/run` tmpfs 下的固定子目录，隔离部署选择获准实例根下的固定相对目录并继承该根的磁盘或 tmpfs 文件系统；两种环境都不为单次操作增设挂载。launcher 在创建目录前、代理在暂存扫描输入前核对可用空间，至少覆盖锁内单份最大扫描输入和 16 MiB 元数据余量；不足则停止本次操作并清理。此后所有 broker 宿主文件只以规范相对路径和稳定根目录句柄解析，不能由调用方传入绝对路径，也不能通过 `..` 或符号链接逃逸。容器内仍使用固定 `/run/...` 目标，测试不能在宿主 `/run` 或 `/var/lib` 留产物。

socket 就绪后，launcher 才以该现存文件和操作身份文件创建尚未启动的父容器，精确读取容器 ID、镜像 manifest 和 operation/service label，经双方继承且无文件系统路径的私有 `SOCK_SEQPACKET` 控制对把这些值及操作身份摘要发送给代理；代理确认后 launcher 才启动这一容器。父连接的宿主 PID/cgroup、实时 inspect、操作身份摘要与请求 `operation_ref` 都必须等于已确认身份，首次观察值不能自行成为期望值。父工作器通过唯一 `mounts` 数组只读看见当前操作身份文件、当前 socket 和解析 socket 根，不挂载整个运行根，也不能提交路径、镜像、命令或挂载；旧操作的身份文件或 socket inode 不能进入新操作。

结束时先删除 socket，等待全部精确子任务退出，再逐项删除并验证整个操作目录消失。

代理为每个解析任务创建 root 持有的 `0:10020/0710` 任务根、解析器仅可写的 `10021:10020/02710` `socket/` 子目录，以及位于不可替换父目录中的 `10021:10021/0400` `invocation.json` 和独立 32 字节凭据。解析器只挂载精确 socket 子目录以及 `/run/secrets/document-parser-invocation`、`/run/secrets/document-parser-credential` 两个只读单文件，不能浏览任务根；父任务只从 `DOCUMENT_PARSER_OPEN` 的 SCM_RIGHTS 响应取得同一凭据 inode 的只读句柄。Parser 的 `/work` 是 `10021:10021/0700`、上限 2 GiB、挂载选项固定为 `nodev,noexec,nosuid` 的 tmpfs，规范输出通过写封闭的 memfd 返回。

安装器在 `/srv/lyraflock-kb/signatures/clamav` 封存三个单链接文件，逐文件核对供应锁并用固定镜像验签，结果写入同级 `clamav-verified.json`。导入代理从受信路径读取凭据，复核当前候选锁、镜像、目录和文件身份。

每道扫描创建一个客户端容器，只读挂载已验签的特征库，通过本阶段的常驻引擎扫描。代理在启动客户端前核对完整容器 ID、锁定镜像引用、精确 `Path/Args` 和唯一的只读特征库绑定挂载。
客户端退出后，代理按同一 ID 核对静态配置、`Status=exited`、允许的退出码、`OOMKilled=false` 和 `Error=''`。特征快照目录的设备、inode 和文件清单摘要前后一致，且引擎身份核对通过后，代理生成容器挂载执行摘要。详见[扫描容器执行证据](import_and_build.md#扫描容器执行证据)。
每次扫描的输入暂存在操作目录的 `malware/<scan_ref>/input`，由代理在本次扫描收尾时清理。客户端的 `/tmp` 是 `10022:10022/0700`、上限 1 GiB 的 tmpfs。

扫描结果必须先由代理在本次操作目录原子发布同次签名验证记录并完成 `KB-SCANNER-SIGNATURE-01`，不会把尚不存在的记录作为代理或父工作器启动前置，也不会因此触发正式持久卷门禁。只有两阶段均为 `clean` 且整包提交成功时，父工作器才把逐项可追溯的九列扫描事实随来源对象写入目录表；拒绝和失败仅终止操作，不制造无法证明的扫描行。

父进程退出、断连、超时或结束时，代理按子容器 ID 停止并核对零残留，再销毁解析凭据、短期签名记录、签名快照和本次运行目录；不得按名称模糊操作其他容器。

<a id="host-secret-root-and-memory-nonpersistence"></a>

解析器在专属 `socket/` 目录中先以 `0660` 创建 `.parser.sock.pending` 并开始监听，再原子改名为
`parser.sock`。最终名称出现即表示权限与监听就绪，宿主和父工作器仍分别执行原身份与认证检查。
中途退出可能留下的临时 socket 与最终 socket 共用协议登记的文件名清单；既有精确清理在子容器
确认退出后核对并删除两者，不放宽对未知目录项、所有者或权限的检查。

<a id="isolated-integration-deployment"></a>

### 5.6 隔离验证部署映射

#### 环境根与路径映射

`candidate-lock.json#/fixed_policies/deployment/environment_paths` 复用内容任务既有的 `production/isolated_test` 环境选择。生产使用本合同原始路径与门禁；隔离部署在启动前固定已批准的受信持久根；临时验证也可使用 `/tmp` 的直接子目录。批准根须为 `root:root` 且无组或其他用户写权限，实际祖先均按原权限核验。资产准备使用本节独立的持久资产根；业务任务不能提交任意根、绝对子路径或新的挂载范围。容器内路径、UID/GID、只读边界和任务协议保持不变，只映射宿主来源。所有路径仍通过稳定根目录句柄解析，拒绝符号链接、`..`、越界和读取期间身份变化。

`runs/<run_ref>/` 保存本次运行状态；可复用原始资产另存于持久资产根，不随单次运行清理。宿主 `/run/lyraflock-kb`、`/var/lib/lyraflock-kb`、`/etc/lyraflock-kb`、`/srv/lyraflock-kb`、`/srv/lyraflock-kb-restore` 与 `/data/lyraflock-kb/models` 分别映射到当前运行的 `runtime/lyraflock-kb`、`state/lyraflock-kb`、`config/lyraflock-kb`、`data/lyraflock-kb`、`restore/lyraflock-kb` 与 `data/lyraflock-kb/models`；模型映射仍只挂载机器锁中精确 revision 的只读子树。源码展开、配置、Secret、socket、日志、PostgreSQL 候选数据库、CAS、导入箱、评测、备份、恢复和临时文件均落入本次运行根；不得借用宿主 `/run`、`/var/lib` 或正式数据树保存测试产物。容器引擎缓存和已批准模型下载位置只作为资产来源，不能承载测试状态或验收结果。

#### 离线资产目录与字节复用

知识库资产须符合 `candidate-lock.json#/fixed_policies/supply_chain/asset_preparation` 的安全约束。默认根、平台用途目录和共享资源布局见[本地资产布局](../../../../scripts/README.md#本地资产布局与资料资格)，实际组路径由资产入口返回。输入标识由所选原锁的组内语义输入派生，资料快照标识沿用原始来源快照身份，不从实际环境反填期望身份。

准备临时文件只能写入同一资产根的 `.staging/<run_ref>`，完整核验后原子发布；不要求资产根与运行状态根位于同一文件系统，也不以重复复制大资产解决挂载。原件每次复用均核对当前所需文件的位置、大小边界和原锁摘要。当前目标、显式传入的来源以及以摘要命名的内容叶均承诺对应身份；字节不符就是损坏，必须保留现场并报错，不当作缺件，不以联网替换掩盖损坏。链接、权限错误或读取期间身份变化也直接失败，不能转为其他来源或网络补齐。

本地增量准备只搜索当前平台和模块目录，旧组名称须为完整的 64 位十六进制输入标识。旧组普通文件仅用于定位。只有相对路径匹配、实际字节也满足当前原锁摘要时，才可复制到当前组。

同名普通文件的摘要不同，表示候选未匹配，保留旧文件即可。按摘要命名的叶文件若与名称承诺的摘要不符，则按损坏处理。
找不到匹配原件时，只报告或补齐当前缺件，禁止改用旧版本或搜索更早 Release。当前资格由当前原锁确定，旧 manifest 和旧组的身份、许可、平台或验证结论均不继承。

#### 资产分发与构建原件

普通资产组以每份原文件的完整字节直接构成 OCI blob 层，不把整组重新打包为 tar。传输 manifest 绑定组身份并描述规范相对路径、原文件层摘要、实际大小与可执行属性的对应关系；重复或越界路径、类型不符与字节摘要不符均拒绝。未变化文件可以按层摘要复用，组输入身份仍按原锁语义计算。传输 SHA-256 不能替代原锁所用摘要算法，包括 npm 的 SHA-512；接收者仍独立核对两者。需要从原快照展开成员的组，先把受限传输成员写到独占暂存，再由当前原锁及原快照核验全部文件及其资格，拒绝缺件或多余文件，全部成立后才发布；传输映射本身不作为依赖、许可或平台选择的依据。项目镜像继续原生复制原 OCI manifest、config 和 layers，并按原构建上下文验证，不套用普通文件组的传输映射。

项目镜像的构建原件由 Linux 专用 `knowledge-base/build-components` 选择，只包含既有构建输入解析器读取的项目服务与解析工作器基础镜像，以及原 `project.runtime_tools` 登记的 Restic 组件；相同基础镜像引用只准备一份，不另登记版本或摘要。上下文生成与核验使用该组，原 `--component-oci-root` 参数指向实际准备组目录；运行组件仍按各自用途准备。原锁直接固定平台 manifest 时，只生成引用该原摘要的本地定位 index，不把它称为上游原 index；原 manifest、config、全部 layer 字节与层顺序均保留。已有项目镜像的选择不隐式扩大到构建基础镜像，准备上下文所需原件由对应步骤明确选择。

缺件默认只报告当前模块缺口，显式联网分发和维护者原始补齐遵守[离线资产准备与分发](#asset-preparation-and-publication)。ClamAV 保持官方验签与单次扫描证明有效期，固定库不按年龄拒绝。镜像和依赖构建、资料导入、查询、评测均离线；公共原始资料复用不授予跨空间 CAS、材料或索引共享权限。

分发索引只证明原锁、原字节和构建输入到制品的可核验关系。扫描时效、环境权限、空间授权、运行身份和验收决定每次重新验证；宿主来源路径变化必须重新核对实际挂载、安装身份和当前时效，不能从缓存恢复已通过结论。Windows 目录不承载 PostgreSQL、Qdrant 或内容数据，正式 Linux 数据卷、加密和恢复门槛保持不变。

#### ClamAV 特征库资产

官方 ClamAV 特征库按独立资产模块 `knowledge-base/clamav-signatures` 选择三个成员叶组，分别保存 `bytecode.cvd`、`daily.cvd`、`main.cvd` 的原字节；单个库更新不重复获取其余未变库。三份原件的版本与构建日期从各自原始头部解析，并与供应链锁记录和完整文件摘要相符。当前锁定三份原件均内嵌 `COPYING`，载明 GNU General Public License Version 2；分发保留完整 CVD 原字节及其内嵌许可和版权文本，不从引擎许可推导数据库权利，也不从通用许可模板推定版本选择条款。安装或更新成功后，新操作直接绑定本实例已验签的只读目录。还原备份或更换文件系统后，需重新安装以绑定新的文件身份。资产发布只证明已锁定版本及字节来源，不表示已经完成某次输入的扫描，也不证明包含所有新威胁特征。维护者显式准备、验签并发布更新，运行端继续使用当前已核验固定版本。

使用者通过 `python -B -m scripts.assets prepare --module knowledge-base/clamav-signatures --online` 获取所选 Release 中与当前原锁一致的版本；无网络时同一命令省略 `--online`，只检查并复用本机已准备原件。官方 CDN 的 CVD 地址会随上游发布变化，维护者的 `prepare --module knowledge-base/clamav-signatures --allow-download` 仍只能补齐原锁字节；返回新版本而与原锁大小或摘要不同即失败，不覆盖已有资产、不改锁、不切换扫描库。发布新库版本须先核验新的官方原件、版本日期和许可，显式更新供应链锁，并按同一干净源码发布流程形成新的 Release；历史固定版本优先从其已发布制品取得。

#### 运行配置与隔离证据

隔离启动复用同一运行实现和限定角色，先核验已绑定根、任务挂载范围与实际权限。故障注入与清理只操作该运行身份拥有的资源。原生工作台实例通过受管配置指定 HTTPS 监听地址与端口。启动前确认实际端口可用，不停止已有占用者。知识内部服务不暴露宿主端口。测试网络和容器按运行身份隔离，连接关系取本合同允许的角色与协议，不复用原应用可写卷。

隔离评测的模型部署绑定来自 root 安装的 `/etc/lyraflock-kb/task-model-provider.json`，由应用 Settings 投影；
生成参数从受理时保存的输入制品读取，凭据通过专用 Secret 文件单独读取。共享知识合同只登记配置职责，不保存环境地址。
具体 provider 编译器校验端点、端口、协议路径和网络允许列表，派生出站许可，并将部署绑定与生成参数共同纳入调用身份；消息不能覆盖端点。
隔离模型观察和评测使用本实例的 `knowledge_application` 网络，不寻找或接入生产网络。
普通聊天与知识对话共用任务模型及同一提供方生命周期。组合根编译部署计划，由模型网关启动、调用并关闭受管提供方。
每次版本评测独立装配资源，使用所属实例的部署绑定和原任务快照；实际调用受共享模型准入约束。

隔离证据沿用 `EnvironmentBindingVerificationRecordV1` 的 `resolved_input_digest` 绑定已选环境、实际根、挂载与运行输入。使用者必须重新核对实际部署输入，不能把隔离环境的通过记录交给生产使用方。结束结果用既有 `limitation_codes` 记录 `isolated_integration_only`，可以说明该资料切片的各项评测和恢复流程结果，不能证明正式持久卷、独立故障域、生产 RPO 或 RTO。隔离库可演练条件状态交接，但结果及该库都不得发布到生产。正式卷要求见[正式数据卷和预算](#62-正式数据卷和预算)，正式恢复要求见[恢复规范](recovery.md#backup-restore-and-recovery)。

#### 应用绑定与更新

应用维护只使用当前知识实例的已登记应用。唯一安装记录为映射后的 `/etc/lyraflock-kb/application-binding.json`，root 所有、`0444`、单链接普通文件；字段由 `environment_paths/isolated_test/application_runtime_binding` 登记，业务请求不能选择目录、账户或服务。

正式应用的容器部署采用 `ContainerApplicationRuntimeBindingV4`，序列化格式为 `schema_version=4`、`runtime_kind=compose`。
正式发布器从已登记计划和实际容器生成部署根、应用数据根、release、完整容器 ID、实际镜像 ID、
完整配置摘要及活动应用存储状态摘要。记录还绑定 `state_root`、`control_helper`、
`control_helper_digest` 和 `maintenance_configuration_digest`；状态目录和维护程序必须位于应用数据根内，
维护时核对程序与配置摘要。

数据根以应用绑定中的显式登记为准，镜像名称与启动命令由该 release 的部署材料确定。
日志轮转参数及随停止释放的 tmpfs 目录同样使用已核发布配置；日志读取要求 local 驱动，可写持久卷
及原运维锁须精确匹配。网关的全部监听地址和宿主端口共同纳入完整配置摘要，支持发布配置中的
多个入口；任一绑定变化都会使维护身份核验失败。
宿主持有安装记录、已登记数据根、`StorageGenerationState`、活动卷和原运维锁的稳定描述符，
正常返回或异常退出均重核同名绑定。只有状态摘要匹配、没有待发布候选、且包含生产 Schema 集合的
`active` 状态可以参与维护。

应用维护和删除须持有所属知识实例的任务目录锁，先对账未完成的应用清理，再操作该实例的绑定。

首装在启动边缘服务前登记提交点。新网关实际启动且配置核对通过后，才发布应用绑定。已有原生绑定和其他部署根的记录均拒绝覆盖。提交后发生故障时保留数据和现场，按原安装记录核对。

观察与接续须核对实际容器配置与持久绑定，成功退出码只记录进程结果。`status` 与 `doctor` 只读核对活动登记的绑定和原存储，发现记录缺失时保持缺失。

正式应用容器发布前，知识安装候选与 PostgreSQL 维护程序实际使用的受信源码合同均须声明 V4。
记录尚未建立也不能跳过消费者版本核验。安装接续和日常维护只接受当前字段闭集的容器绑定。
拒绝不符合当前结构的记录，既有数据与运行材料保持原状。

应用维护锁核对冻结的知识实例、端点方案和原目录身份。查询准入还要核对完整制品及原绑定。仅支持同版本恢复。恢复期间保持边缘服务关闭，在独立空目标中核对同一冻结窗口的应用、知识库、索引和原文。任何材料缺失或身份不符时保持隔离。

#### OCI 工作台的应用绑定

节点应用工作台 Compose 计划后，发布器从真实 Web 和网关容器、已登记的工作台 PostgreSQL 活动代次生成 `runtime_kind=compose`、`workload=workbench` 的安装记录。记录绑定两个实际服务名、完整容器 ID 和配置摘要，以及状态目录、上传目录、运行锁和维护资源配置。发布和移除与资料删除在同一个实例任务目录上取锁，已有待对账的应用任务先按原绑定恢复。

永久删除沿原操作范围处理上传表、暂存文件、导入副本和引用该资料的回答。工作台操作执行器使用上传域与应用域的专用维护角色，PostgreSQL 数据目录仅用于核查原关系文件和 WAL 的退休。生产者和独立观察者分别读取两路容器日志，逐条校验工作台事件与已登记的网关元数据。证据工作器按原状态卷、上传目录身份、截止时间和清理修订核对结果。任一资料副本、账户范围或存储身份无法核实，原义务保留待对账。

#### 原生实例与查询装配

原生工作台实例使用同一记录入口的 `runtime_kind=systemd` 形态。安装器从实际布局、系统账户、两项服务单元和配置文件生成记录，绑定唯一应用状态目录、PostgreSQL 实例与数据库身份、代次、职责 Secret、上传目录、原锁 inode、受信维护程序与配置摘要；维护时再核验实际文件。停止工作台后，账户和上传数据仍在维护范围内。更新时保留数据目录身份，拒绝覆盖其他运行形态、实例或账户。知识宿主只调用摘要已核对的固定程序；工作台负责 systemd、暂存和日志格式，应用 PostgreSQL 删除继续复用正式实现。项目任务镜像不导入工作台包，也不把 systemd 服务伪装成容器。
该进程的 PostgreSQL 连接同时携带固定服务名与已选闭集端点的数值 `hostaddr`，由数值地址决定实际路由；建连后继续核对生效的服务名、地址、角色、数据库、端口及服务端状态。工作台无需将宿主 `/etc/hosts` 文件绑定进服务命名空间，宿主名称文件的原子替换不影响知识目录和会话历史。固定端点不可达或身份不符仍拒绝读取。

统一原生实例从已登记的 systemd 单元启动。查询安装输入中的 `task_model_environment` 指向已受信的当前应用正式环境文件，`timezone_wheel` 指向锁定时区资产。
安装器复用应用 Settings 和唯一任务 provider 编译，将非秘密部署绑定及应用运行参数写入本次 `runs/<run_ref>/config/lyraflock-kb/task-model-provider.json`，仅映射到评测单元的 `/etc/lyraflock-kb/task-model-provider.json`。
该文件不保存动态生成策略；版本评测执行时将受理制品的 `model_binding` 与部署绑定共同编译，核对服务、资源和完整参数身份。校准采集和阈值回放不装配主模型。
模型凭据单独写入受管 Secret，通过原有单次任务交付和清理流程使用，不复制其他应用认证配置；无认证 provider 的凭据文件为空。
安装器同时登记 `query-reader-mounts.json` 的精确资料读取映射；安装与执行分别核对实际文件、映射及候选描述符。

查询读取映射由知识库公开 adapter 从当前候选和已打开的部署根推导并核验，安装器与工作台复用该入口。
知识查询只交付 PostgreSQL 查询读者和 Qdrant 只读凭据；模型凭据是否必需由当前 provider 声明及实际服务决定，
继续独立按上述部署绑定交付，工作台额外控制凭据只属于工作台。

#### 应用在线清理

资料撤权、分享收紧与删除沿原待办执行，清理执行器不停止或启动 backend、gateway。
宿主核对安装、账户、配置及实际运行实例；容器形态绑定完整容器 ID，原生形态绑定原 `InvocationID`。
一次性执行与独立观察均持原运维锁的共享运行租约，防止清理期间替换安装或卷；应用继续服务。
任务身份和恢复上下文在结果未知时保留，精确核对本次维护写入者结束后才清理其运行资源。

应用 PostgreSQL 在同一写事务中取得排他资料投影锁，记录资料范围的最高撤权修订，并擦除受影响任务、消息、回放和幂等副本。
任务受理和步骤结果写入核对持久撤权边界；已采用内容的旧状态由任务修订比较阻断，
消息冻结和提交在同一写事务中核对原任务轮的撤销状态，防止迟到正文重新落库。
访问变更只清理生效修订以前的结果；当前修订下重新授权的内容及无关资料继续可用。
空间、来源谱系、来源版本或知识版本的永久删除始终匹配原对象，不因后续访问修订变化而解除。

逻辑清理提交后，专用维护身份执行关系重写与在线 WAL 退休。生产者和观察者分别读取实际数据库记录及
PGDATA 目录，核对范围内零残留、旧关系文件消失和指定 WAL 边界已退休；观察者不重复逻辑删除或关系重写。
数据库身份摘要绑定实例、database_id 与存储代次；宿主另核验 PGDATA 与状态卷的设备及 inode，数据库连接
核验 Schema 版本和 catalog 指纹。逻辑范围、关系清单和物理清退分别形成摘要，并与同一清理修订对应，允许无关业务写入。
尚未取得退休证据时，维护仅在原预算内执行检查点与 WAL 切换；预算耗尽或证据缺失时保留待完成义务。

原生上传副本的发布与清理共用上传账本事务。维护按原空间、来源或权威材料版本识别封存包，
核对内容摘要后清理命中副本，再删除上传登记；新修订下已确认的包保留。
迟到的导入交接必须重新核对登记及清单，已清除的上传不能重新发布。独立观察重新扫描导入箱和上传目录，
核对结构、完整性、安全删除和零残留；导入准备区存在未处理副本时不声明完成。
任务容器使用安装登记的实际 UID/GID，无网络、数据库凭据或附加能力。

原生工作台的保留日志由其安装程序逐条流式读取完整 journal 历史，校验当前诊断元数据及固定服务事件，再计算原始记录摘要；独立观察重新执行同一完整读取。日志不使用时间裁剪、尾部采样或空流替代，也不把正文和自由异常消息当作元数据。HTTPS 错误日志从产生处移除请求和自由堆栈。历史日志若保留正文或未知格式，永久清退不能完成；维护者须先定位并按日志保留授权处理原记录。上传、日志和服务身份都进入原外部观察，由正式任务再次核对原安装、原任务、原启动和实际目录身份。

宿主固定采集终点，两次读取原容器至该时刻的全部 stderr 和 stdout，分别比对两个通道的摘要。轮转引起的记录缺失或变化会中止核验。
每条记录含终止换行最多 4 MiB，两服务原始日志合计限 1 GiB。日志可嵌入 4 MiB 以内的 JSON 消息。超过消息上限时，帧头分别记录各通道的字节数，随后传输原始日志。
维护助手和任务工作器分别核验全部记录。单行损坏、内容未登记、超出读取预算或运行身份变化时，无法形成完整观察。两次观察之间允许合法日志追加和无关上传。
既有加密备份继续受运行时 8.7.13 的保留、删除重放和恢复前禁读规则约束。

#### 运行退出清理

结束时先停止并回读本次精确容器和进程身份，再清理相应运行目录、Secret、网络与挂载；清理失败保持隔离并报告具体残留。共享资产按资料权利和保留期独立清理，不随单次运行删除。

## 6. GPU、数据卷、评测目录与删除

### 6.1 GPU 绑定

root 安装输入指定一块 GPU 的 UUID，安装器核对该 UUID 存在于宿主 CDI 设备列表。候选环境绑定还要求现场证据核对该卡的 PCI BDF、UUID、驱动和容器工具链；仅有设备列表命中不能证明选卡身份。容器只能使用 UUID，禁止 `0`、`1` 等易变化序号。候选锁保存资源和软件准入条件，现场身份不进入仓库。

| 用途         | 身份来源     | 固定约束                                     |
|--------------|--------------|----------------------------------------------|
| 知识嵌入 TEI | 宿主安装绑定 | 只挂载选定 BDF 对应的 GPU UUID               |
| 任务模型调用 | 模型网关配置 | 复用已核既有模型服务，不修改共享服务资源配置 |
| 其他 GPU     | 无           | 知识组件不挂载或使用，不改变已有进程与服务   |

单 GPU 固定资源配置：

| 资源                 | 固定值      |
|----------------------|------------:|
| TEI 显存上限         |     2.5 GiB |
| 系统和波动保留       |       8 GiB |
| 新资料导入启动前空闲 | 至少 10 GiB |
| TEI 预热后空闲       |  至少 8 GiB |

知识单卡在所选 GPU 和数据卷均有余量时在线处理已接收的资料。安装器将 TEI 的设备 UUID 和合同中的显存阈值写入本代容量配置。工作台唤醒导入前先检查实际知识数据卷的字节和 inode，再核对指定 GPU。资源不足时，队列按实例间隔 30 秒重查；检查通过后启动原操作，宿主领取时再次核对。既有问答继续使用原模型配额。
任务模型的输入、输出、截止和调用许可由同一模型网关维护。共享模型服务的运行配置归宿主管理，知识任务不据自身安装声明重配该服务。

### 6.2 正式数据卷和预算

| 中文属性       | 固定要求                                                 |
|----------------|----------------------------------------------------------|
| 块设备         | `/dev/vdb`                                               |
| 使用方式       | 知识库独占                                               |
| 静态加密       | LUKS2                                                    |
| 文件系统       | Linux POSIX                                              |
| 挂载根         | `/srv/lyraflock-kb`                                      |
| 最小容量       | 300 GiB                                                  |
| 初始化最小可用 | 260 GiB                                                  |
| 正式预算       | 200 GiB                                                  |
| 最小保留空闲   | 60 GiB                                                   |
| 绑定证据       | LUKS UUID、文件系统 UUID、设备链、挂载参数和实际可用容量 |

| 用途                   | 目录                                             | 上限        |
|------------------------|--------------------------------------------------|------------:|
| 内容寻址存储           | `/srv/lyraflock-kb/cas`                          |      50 GiB |
| 导入箱                 | `/srv/lyraflock-kb/inbox`                        |      10 GiB |
| 规范和派生内容         | `/srv/lyraflock-kb/canonical`                    |      30 GiB |
| Qdrant                 | `/srv/lyraflock-kb/qdrant`                       |      45 GiB |
| PostgreSQL             | `/srv/lyraflock-kb/postgres`                     |      10 GiB |
| 快照和构建暂存         | `/srv/lyraflock-kb/snapshot-staging`             |      35 GiB |
| 模型、病毒特征库和日志 | `/data/lyraflock-kb/models`、`signatures`、`log` | 合计 20 GiB |

任何目录不得借用其他目录额度。逻辑大小、文件系统分配、Qdrant 快照、PostgreSQL WAL、删除重写和日志峰值都计入预算。

### 6.3 持久目录挂载规则

| 中文运行单元 | 机器名                       | 允许挂载                                                                                | 权限                                 |
|--------------|------------------------------|-----------------------------------------------------------------------------------------|--------------------------------------|
| 数据库       | `kb-postgres`                | `/srv/lyraflock-kb/postgres`                                                            | 独占读写                             |
| 检索服务     | `kb-qdrant`                  | `/srv/lyraflock-kb/qdrant`                                                              | 独占读写                             |
| 导入父任务   | `kb-import-build-worker`     | 当前包的 `import_package_inbox`、当前空间的 `space_cas`                                 | 导入箱只读，空间内容存储可写         |
| 构建父任务   | `kb-import-build-worker`     | 当前尝试的 `build_attempt_staging`、当前空间的 `space_cas`、`embedding_tokenizer_model` | 暂存和空间内容存储可写，模型只读     |
| 应用后端     | `backend`                    | 规范内容根目录 `/srv/lyraflock-kb/canonical`                                            | 只读；不见导入箱或内容寻址存储根目录 |
| 嵌入服务     | `kb-tei`                     | 当前版本锁定的嵌入模型修订目录                                                          | 只读                                 |
| 备份任务     | 见 5.2 节                    | 当前备份暂存；Restic 另只读内容寻址存储、规范内容、模型、特征库和候选锁                 | 只处理清单列出的成员                 |
| 恢复任务     | 见 5.2 节                    | 当前恢复操作子树                                                                        | 仅隔离目标读写                       |
| 评测任务     | `kb-release-evaluation-once` | 本次任务的控制 socket 与知识控制库                                                      | 子进程只读资料；宿主事务保存观察     |
| 本机命令任务 | `kbctl`                      | 本次请求只读文件；命令所需最小目标                                                      | 无长期写入                           |

导入父任务还会只读挂载本次操作的内容任务代理 socket、文档解析器 socket 目录和操作身份文件。
解析工作目录位于父容器私有的 `/tmp/<operation_ref>-<package_ref>-<claim_ref>`，由导入操作、导入包和本次领取共同标识，退出时清理。

构建父任务与 `kb-tei` 只读使用同一个嵌入模型修订目录。宿主根据候选组件、四个分词器文件和冻结的 wheel 清单解析 `TokenizerRuntimeBindingV1`，
在该任务的运行目录独占创建 `embedding-tokenizer-binding.json`，并只读挂载到 `/run/lyraflock-kb/embedding-tokenizer-binding.json`。
文件记录密封任务输入、启动引用、候选基线和工作器配置的绑定关系。正常退出、失败及恢复均按该任务的运行文件清单逐项核验和清理。

构建工作器在本次尝试目录暂存规范证据。宿主 root 核验文件并固定所有者和权限后，将只读版本树发布到
`/srv/lyraflock-kb/canonical/<space_ref>/<knowledge_version_ref>`。控制面回读完整清单后才可采用。
发布位置和顺序见 `candidate-lock.json#/fixed_policies/storage/canonical_evidence_publication`。
已发布证据由 `evidence_content` 负责清理，未采用尝试的暂存目录由 `build_workspace` 负责。

后端在服务启动时只读挂载规范内容根目录，与导入箱、原始内容存储和构建暂存隔离。
生产查询按数据库当前启用的空间和知识版本定位正文，打开后校验文件身份与摘要。切换启用版本只更新数据库，挂载持续有效。
离线候选评测按目标绑定读取，原文读取按已冻结的来源和版本读取，两者共用文件校验。路径与读取权限见[正文读取边界](import_and_build.md#23-正文读取边界)。

### 6.4 磁盘空闲阈值

| 实际空闲 | 固定动作                             | 仍允许                         |
|----------|--------------------------------------|--------------------------------|
| ≥ 90 GiB | 正常执行合同允许的操作               | 全部合同允许的操作             |
| < 90 GiB | 不启动新资料导入；在途任务收尾或取消 | 查询、撤权、清理、备份         |
| < 60 GiB | 禁止新增持久字节                     | 撤权、关闭空间、清理、恢复诊断 |
| < 45 GiB | 紧急容量状态，不自动修改空间生命周期 | 撤权、关闭空间、清理、恢复     |

无法回读实际空闲容量时按最低档处理。PostgreSQL 10 GiB 预算必须保留关系重写、WAL 峰值、撤权和删除所需余量。

工作台可通过安装配置显式选择 `storage_capacity_profile=development_workbench`，对应暂停新导入、阻止普通新增持久写入和紧急状态的阈值分别为 60、40、30 GiB。缺省 `production` 仍采用上表；容量策略只接受这两个当前名称。策略身份经宿主装配和密封任务输入传递，不能按 IP、目录或网页参数推断。构建的空间 CAS、完整规范材料暂存、证据片段暂存及其目录创建均使用同一密封策略。两套策略都读取数据卷实际可分配的字节和 inode，沿用相同的 inode 下限、单文件、单包及工作台配额。

处理中心显示“等待存储空间”时，可在系统日志的“知识数据容量”核对。同卷的快照和镜像副本也占用可用空间，归档闲置副本或扩容后，原操作会自动继续。`development_workbench` 策略下的紧急状态返回可恢复的知识能力不可用，容量恢复后重新判定，不把临时容量压力写成永久关闭空间。取消、失败登记、撤权、清理和恢复诊断继续可用；正式卷规格、数据库预算和灾备要求不随该容量策略放宽。

<a id="release-acceptance-data-boundary"></a>

### 6.5 评测内容保存

定义、单项观察与评阅保存在 PostgreSQL 知识控制库，容量计入同一数据库部署预算，不另设评测正文目录或文件限额。
执行描述只含引用，定义按修订保存，正文按来源关系授权并逐项有界读取。同一运行、样本和评测项目的记录不可覆盖，重传只返回原记录。
评测子进程没有正文输出目录或控制库写凭据，内容通过本次 socket 交由宿主事务保存，普通日志只记录引用、阶段与数量。

可复用定义随来源生命周期和显式修订管理，不因一次运行结束而删除标准事实。待评阅结果与仍被知识版本采用的观察保留到其引用解除；
其他已结束结果的正文最多保留 720 小时。回收、撤权、权利到期和空间关闭优先执行；删除正文后保留必要无正文身份及操作状态。
内容评阅仅保存不可改写的内容身份、责任账户、方式、代理和计数，不能成为已删除回答的副本。定时保留清理复用既有维护入口，完成状态以原操作及删除义务记录为准。

### 6.6 在线删除时间线

本地构建清理沿 `candidate-lock.json#/fixed_policies/deployment/operation_task_profiles/kb-deletion-once` 和现有 `OneShotTaskResultV1` 运行。其中本地配置的固定 Docker producer 使用 `root:root`、丢弃全部 capability 后仅增加 `DAC_OVERRIDE`、只读根文件系统、无网络、无数据库或管理 Secret；只能挂载由领取身份派生并经稳定 FD 绑定的精确父目录到 `/target-parent`。父目录及兄弟对象可见，但删除前须固定唯一 leaf 与 inode；初始不存在时不删除目录项，同名换绑、特殊文件、跨设备或其他已采用尝试必须拒绝。

producer 与独立 observer 在形成文件目标缺失结果前，均沿同一稳定父 FD 确认精确 leaf 缺失，执行 `fsync` 后再次确认缺失；同步或复核失败保持结果未知。独立 observer 保持只读目标挂载，不新增、改名或删除目录项，并重新查询宿主生命周期；元数据同步不重放删除。真实 Docker 退出记录不冒充宿主执行证明。

| 中文清理范围         | 固定实际位置或证明来源                                                                                               | 执行及独立回读职责                                                                                                                                                                        |
|----------------------|----------------------------------------------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 构建工作区与快照暂存 | `/srv/lyraflock-kb/snapshot-staging/build/<attempt_ref>`                                                             | 每次构建用一项 `build_workspace` 义务清理并独立核验这棵树，全部完成后才能封存。                                                                                                           |
| 规范证据             | `/srv/lyraflock-kb/canonical/<space_ref>/<knowledge_version_ref>/<attempt_ref>/sha256/<first2>/<next2>/<digest_hex>` | 只删除唯一义务对应的 SHA256 叶，不扩大为版本树或其他尝试                                                                                                                                  |
| 失败规范树           | `/srv/lyraflock-kb/canonical/<space_ref>/<knowledge_version_ref>`                                                    | 只接受同失败操作的未采用版本，版本态为 building/failed，尝试态为 revoking/failed/orphaned；版本根仅可为空或含绑定 attempt，其他尝试拒绝；绑定尝试内未登记额外叶一并删除                   |
| 写入凭据             | `/run/lyraflock-kb/secrets/<build_operation_ref>/qdrant_writer_jwt`                                                  | 同尝试真实 Qdrant 撤权及旧凭据负向验证成功，加上独立文件缺失回查；文件不存在不能代替服务端撤权                                                                                            |
| 工作任务目录         | `/run/lyraflock-kb/task-input/<build_operation_ref>`                                                                 | 仍由原 root 监督过程按目录账本清理；本地删除任务只独立回查该精确目录不存在                                                                                                                |
| 尝试缓存             | 原构建父容器的 `/tmp` 私有 tmpfs                                                                                     | 构建目录的生产者与独立回读者均核对同次开机的原父任务已退休，精确匹配的所有状态容器为空，证明该私有 tmpfs 已释放。成功封存采用这份证明。失败、取消及旧尝试已登记的缓存义务按原身份独立回读 |

缓存生命周期证明由 root 独立观察当前 Docker 状态和 owner 文件产生；不称为历史完整容器 ID 回读，也不缓存先前通过记录。有任何候选容器就拒绝，本地删除任务不得按 labels 批量删除。清理程序自身只核验密封任务与宿主证明的绑定；独立 observer 必须重新产生宿主事实。失败或未知时原义务保持未完成。普通任务不继承清理 capability，`kbctl` 仍无宽目录写挂载。

PostgreSQL 的 `postgres_relation`、`postgres_wal` 和 `identifier_alias` 选择同一父 profile 内唯一数据库配置：复用控制职责的 `10031:10100`，只读根文件系统、无附加 capability、无本地数据写挂载，仅消费 `postgres_control_service_credentials` 单文件，并只连接 `knowledge_data` 的固定 `.82` 地址。数据库地址由所属实例的 `network_plan` 和固定角色偏移生成，地址与 Secret 不接受任务参数或环境变量覆盖。父 profile 摘要覆盖本地、知识数据库和应用清理三类配置；领取前先核共用宿主能力，再在同一行锁内按候选核对唯一目标配置。执行与独立 observer 按同一密封任务选择，结果仍使用原完整任务与父配置摘要。数据库物理维护和独立回读遵循控制面对应删除合同。

`T0` 对显式撤权或空间关闭取原命令的 `operation.accepted_at`，对权利到期取原 `rights_expires_at`；任务延迟不重置删除期限。已有备份时，首个本机事务写入待发布标记、异机任务和按实际位置展开的删除任务，待发布标记立即阻断读取；异机记录上传并读回成功后，最终本机事务才更新当前状态、`access_revision` 和 `access_change`。未启用备份时，当前状态、访问修订、访问变化记录和必要删除义务在首个本机事务直接提交，不创建异机发布任务。

| 时间         | 必须完成                                                                                                                                       | 失败动作                   |
|--------------|------------------------------------------------------------------------------------------------------------------------------------------------|----------------------------|
| T0           | 立即阻断受影响内容的查询与最终提交；受影响消息原内容不可公开读取                                                                               | 空间或受影响内容保持不可读 |
| T0 至 T0+20h | 构建并校验不含目标内容的新知识版本                                                                                                             | 继续阻断目标内容           |
| T0+20h       | 新知识版本仍未启用时关闭受影响空间                                                                                                             | 不得继续使用旧版本         |
| T0+24h 前    | 删除在线内容寻址存储、规范内容、集合/点、别名、缓存、WAL 可恢复范围、日志、评测内容、应用 PostgreSQL 关系与在线 WAL 和外部读取缓存中的目标字节 | 空间保持关闭               |
| 最长 30 日   | 旧加密备份到期删除                                                                                                                             | 恢复必须先应用最新访问变化 |

应用删除沿[在线清理](#应用在线清理)执行，保留 `revocation_operation_ref` 及撤销状态；
答案、补充问题、历史上下文、私有运行快照和步骤输入输出属于擦除范围。
用户原始输入保留，不因文本相似而删除；长期审计由控制面操作和删除任务承担。
该维护动作不由日常权限拒绝触发，临时拒读仅阻断交付。

删除验证记录至少绑定 `deletion_obligation_ref`、`space_ref`、受影响材料清单、在线位置清单、逐位置结果、替代 `knowledge_version_ref`、旧集合清单、写凭据撤销、缓存/别名归零、WAL/备份对应关系和应用 PostgreSQL 删除结果。开发评测摘要不参与删除完成判定；任一实际在线位置未知即未完成。

<a id="installation-identity"></a>

## 7. 安装身份与资源隔离

`service-installation.json.instance_resources` 是实例物理资源的唯一声明，结构由
[KnowledgeInstanceResourcesV1](../../../../src/agent_contracts/deployment/knowledge_instance.py) 定义。
它显式保存实例 ID、端点方案、三类实际网络、持久服务及任务前缀、target、日志命名空间、
操作者组/GID 和运行制品根。任务、查询、诊断、维护及清理均消费这一登记；目录形态不决定网络地址。
操作者账户须在最终授权核验前加入该实例的组；只为被授权的管理身份登记成员，不借用其他实例的工作台账户。
候选锁中的服务名、网络名和宿主路径表示逻辑角色，部署能力将其映射为本实例的实际资源；容器内路径保持合同定义。
持久服务前缀和临时任务前缀互不包含，避免同一单元落入两类归属。宿主路径先核对绝对路径和父目录穿越，再映射到实例资源根。

运行制品根为 `/opt/lyraflock-kb/instances/<instance_id>/<generation>`，Python、helper、工作台环境分别位于
`python`、`libexec`、`workbench`。完整候选使用独立代次准备；代次通常采用初始提交号，实际加载代码的身份
必须核对安装 wheel、helper 和镜像摘要，不能从路径名推断。
安装锁按实例 ID 隔离。首装拒绝已有服务、已登记目标和非空目录。不同实例使用不重叠的端点及资源名。

工作台安装记录中的 `knowledge_instance_resources` 与知识侧登记一致，当前仅接受 schema `3` 完整记录。
查询部署绑定使用 `schema_version=3`，包含实例 ID、完整部署资源身份与唯一 `network_plan`，
并以逻辑网络键保存实际网络名、网络 ID 和地址；发布冻结、Compose、候选查询、诊断及读取者核验
必须消费同一绑定。每个知识实例只绑定所属应用，删除与恢复不跨实例。
查询恢复保留原冻结记录：普通文件允许在同一设备上按原路径、内容摘要、长度、权限、所有者和 ACL 等价还原，
不把历史文件 inode 当成可备份的内容身份；目录仍须保持原 inode。每次读取内部继续核对同一单链接文件及目录能力，
读取期间替换、内容差异、设备变化或目录换绑均拒绝。

### 7.1 宿主程序与项目镜像来源

宿主 `kbctl-launch`、绑定探针、工作台和 `project-service` 中的项目 wheel 使用同一份构建清单及源码提交。
`service-installation.json` 用 `source_commit` 登记提交，用 `runtime_candidate_identity` 登记清单和 wheel 摘要。
宿主程序编排 `kbctl` 命令，项目镜像内的 `kbctl` 按固定入口执行，知识版本评测程序也随该镜像构建。

### 7.2 构建清单与镜像核验

任务预检核对 `project_build_manifest`、项目构建上下文、wheel 清单与 RECORD、镜像标签和 OCI 导出摘要。
验证包的 `image_verification_root/build-input-manifest.json` 必须与实际构建清单逐字节一致。
镜像记录从同一份稳定读取的内容核对 `record_digest`、来源提交和 OCI 摘要。同一提交的不同 wheel 也会被拒绝。

<a id="verification-matrix"></a>

## 8. 验收、启用、回退与故障

### 8.1 验收原则

验收记录保存精确源码修订、环境身份、实际执行的样例、可复核观察及未清理资源。
正常、拒绝、边界值和故障行为按所属合同验证；跳过、超时、结果未知或未清理资源不能记为通过。
安全失败不由平均质量抵消。开发评测的质量结论单独保存，不充当资料启用证明。

### 8.2 检查范围

| 范围             | 合同所有者                                 | 必要观察                                                                      |
|------------------|--------------------------------------------|-------------------------------------------------------------------------------|
| 空间与数据库     | [控制面](control_plane.md)                 | 空间解析、默认拒绝、角色权限、迁移身份、复合外键与幂等对账                    |
| 资料导入与构建   | [导入与构建](import_and_build.md)          | 不可变包、扫描解析、完整性、资源限制、独立集合和写凭据、取消与迟到结果        |
| 权利、撤权与删除 | [治理](governance.md)、[恢复](recovery.md) | 收紧先阻断、删除义务、回收恢复、备份后防复活与超期处理                        |
| 查询、证据与消息 | [查询与回答](query_and_answers.md)         | 当前授权、正文读取、模型输出验证、提交前复核、PostgreSQL 原子提交及引用重授权 |
| 开发评测         | [评测](evaluation.md)                      | 冻结目标与样本、运行观察、评阅、质量结论及隔离资源清理                        |
| 部署与恢复       | 本文、[恢复](recovery.md)                  | 固定制品和网络、进程与容量、异机快照、隔离恢复及实际 RPO/RTO 观察             |

### 8.3 首次启用

应用组合根使用唯一 `KnowledgeQueryPort`；`knowledge_audience_kind` 字段合同对全部实例固定存在，
不使用逐实例开关。会话创建只验证显式范围，知识消息查询在必要依赖不可用时失败关闭。
首次接入批准的私有或公共知识流量前必须：

1. 控制、资料、查询、消息和访问链路按第 8.2 节完成对应验证，输入合同一致。
2. 锁定制品、项目镜像和环境绑定回读一致。
3. PostgreSQL 已按空目录初始化顺序完成建库与当前目录核对，Qdrant、TEI、网络、卷、GPU 和文件 Secret 就绪。
4. 宿主绝对时钟同步检查通过，受管进程与数据库按第 4.4 节使用 UTC。
5. 本次启用资料的权利、扫描、解析和构建完整性条件已通过；公共种子质量检查另行进行。
6. 应用会话库只接受空库初始化或精确当前结构重开；查询、原子提交、引用、历史授权与删除完成相应集成验证。知识查询不读取应用测试报告，也不把报告摘要当成运行许可。
7. 知识版本状态为 `ready`，封存索引和当前资料权利有效；开发评测状态不参与启用判断。
8. 没有未对账关键操作或到期删除任务。
9. 执行 `knowledge_version.activate.v1`，以预期修订号原子切换。
10. 用批准范围的私有或公共测试流量完成端到端回读；不得用功能开关改变字段合同、分流或回退。
    `auto` 模式由模型按需使用所选空间的授权知识工具；无需资料的消息可直接回答，显式 `disabled` 时不提供知识工具。

`RECOVERY-OFFHOST-01` 未关闭时，不得声称生产恢复、RPO 或 RTO 已就绪。

### 8.4 回退

回退版本必须仍由不可修改的成功构建尝试产生，满足当前 `access_revision`，不含已撤权内容，删除任务已对账，访问规则可判定，写凭据已撤销，快速安全测试样例通过。

回退顺序：

1. 停止新资料导入和知识版本启用。
2. 取消活动构建并撤销其凭据。
3. 保持撤权、关闭空间和删除任务继续运行。
4. 选择满足当前访问状态的旧知识版本。
5. 运行快速安全测试样例。
6. 用 `knowledge_version.activate.v1` 原子切换。
7. 验证历史消息重授权和撤权安全内容。
8. 删除失败知识版本并对账未知结果。

没有合格版本时关闭受影响空间，不能选择更旧或状态未知的版本。回退不得恢复旧回答正文、旧引用授权或已经提交的删除任务。

### 8.5 故障优先级与关机

下表磁盘数值适用于 `production`。安装选用工作台容量策略时，按[磁盘空闲阈值](#64-磁盘空闲阈值)处理。TEI 不可用影响依赖嵌入的查询。启动新导入前核对选定 GPU 的实际余量，余量不足或观测不可用时，已受理的工作台收件保留在队列中。

| 优先级 | 故障                                   | 固定动作                       |
|-------:|----------------------------------------|--------------------------------|
|      1 | 当前访问状态、撤权、跨空间或完整性故障 | 关闭受影响空间                 |
|      2 | 最终提交或历史安全内容故障             | 禁止提交和公开读取             |
|      3 | 空闲低于 45 GiB                        | 紧急容量状态；不自动关闭空间   |
|      4 | 空闲低于 60 GiB                        | 禁止新持久写入                 |
|      5 | 查询资源饱和                           | 拒绝新请求，不扩队列           |
|      6 | TEI 不可用                             | 依赖嵌入的查询失败             |
|      6 | 指定 GPU 余量不足或无法观测            | 新导入排队，保留已受理收件     |
|      7 | 备份或恢复故障                         | 保持恢复阻断并对账             |
|      8 | 单次知识版本构建失败                   | 删除失败结果，不影响旧合格版本 |

关机先停止受理新查询、资料导入和命令，有界等待后取消剩余查询与构建，停用凭据，对账最终提交和外部任务。依次停止后端、TEI、Qdrant 和 PostgreSQL，核实一次性任务、挂载和临时凭据均已清空。

重启按相反顺序启动并逐项核实就绪状态。数据库仍有无法接管的 `running` 构建时，经受控取消入口撤销凭据并清理旧集合、工作目录。继续该构建需要新尝试和新 JWT。在线收件由导入租约和资源条件决定，整机灾难恢复还须满足恢复及撤权核验要求。

<a id="release-and-rollback"></a>

### 8.6 初始化与同版本恢复

使用新的 `run_ref`、空库、空存储、独立账号和密钥初始化。知识 PostgreSQL 通过 `apply_catalog_schema`
安装当前结构。已建实例只允许核对精确目录与安全身份。见[数据库基线与安装范围](#数据库基线与安装范围)。
预发布版本不作为升级基线。恢复须在同版本隔离环境中核对备份的完整性及数据、附件、知识资料和访问权限。

应用 PostgreSQL 由迁移角色原子初始化应用 Schema；已有任一应用 Schema 时拒绝覆盖。
运行角色只接受当前目录及实例身份重开。应用启动不修改知识库结构；两个数据库不构成原子事务。

恢复后核对原持久任务账本、目录归属和运行绑定。非法路径与未完成的任务仍须隔离处理。
受管定时器从系统清单按实例命名空间筛选；完整退役后的空清单有效，不能当作停止隔离失败。

PostgreSQL 创建与访问配置共用挂载核验：PGDATA 必须由声明的精确 bind 覆盖，
锁定镜像声明且未被显式挂载覆盖的匿名父卷可保留，其他卷、重复目标、错误驱动或读写属性均拒绝。
镜像声明的父卷不替代 PGDATA，也不改变备份和数据生命周期的责任。

<a id="current-blockers"></a>

## 9. 部署证据与关闭能力

环境、资料和恢复证据分别核验。机器锁登记证据结构与阻断状态，具体环境是否满足条件
由已安装的身份记录和实际回读决定；修改文档不能代替真实观察。

| 证据范围 | 必要内容                                               | 不满足时的边界                 |
|----------|--------------------------------------------------------|--------------------------------|
| 环境     | 镜像、当前结构、启动器、网络、GPU、卷及扫描签名身份    | 不声明对应部署与持久写能力就绪 |
| 资料     | 所启用来源的权利、扫描、解析和构建完整性               | 不启用该资料所在候选版本       |
| 恢复     | 独立 SFTP 仓库、服务器保留快照、隔离恢复与删除后防复活 | 不声明生产恢复及 RPO/RTO 达标  |

文件库使用所属实例绑定的模型识别图片和扫描页。原生安装器把 `visual-recognition` 和 `visual-backfill` 装入该知识实例的宿主命令目录。解析容器保持离线。工作台按当前授权查询已发布版本。

目录监听、实时连接器、动态同步、跨空间联邦检索、历史 `as_of`、
自动财务业务、资料公式执行、未经声明的数值推导、reranker、learned sparse、GraphRAG、高可用集群、跨区灾备、
引用 SSE、v2 公开 API/消息格式、运行时下载、动态插件、MinIO、pgvector、Elasticsearch
和未锁定替代组件均不属于当前知识链路。管理 HTTP 由工作台提供。
任务计算器支持显式受限算术及同币种金额单位换算，计算记录随结果保留原来源与权限依赖。

部署不增加常驻控制进程、正文服务、宿主任务守护进程、未登记网络或端口、应用数据盘、
评测专用永久卷、容器引擎套接字或 Windows/WSL 正式数据挂载。环境绑定只填入实际 GPU UUID、
卷身份与容量、锁定制品摘要、扫描签名及异机恢复目标等可回读值，不改变组件、协议或算法。
