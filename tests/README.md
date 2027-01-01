<a id="测试边界与准出"></a>

# 怎样选择测试和判断验收结果

请根据改动范围选择要运行的测试。正式发布前的完整验收还需要相应的环境和记录。请单独列出跳过和未运行的用例。

**修改智能体或协作功能**　调整目录权限或版本选择时，请查看[目录用例](integration/tasks/test_agent_directory.py)和[接口用例](integration/business_workbench/test_agent_api.py)。要限制哪些智能体可以参与，请查[角色策略](unit/tasks/test_agent_policy.py)。改动步骤依赖或重算逻辑时，请检查[协作单测](unit/tasks/test_collaboration.py)和[工作台协作接口](integration/business_workbench/test_collaboration.py)。优先运行覆盖这次改动的测试，并注明哪些外部服务没有测到。

- **页面和接口**　从[前端开发步骤](../docs/development/first_change.md)选择相关组件用例。接口变化时另核对 OpenAPI、TypeScript 类型和服务端授权。
- **后端逻辑**　用[验证阶梯](#验证阶梯)选择测试目录。核对允许和拒绝两条路径、状态变化与副作用。不要为扩大覆盖率复制断言。
- **文档**　按[维护约定](../docs/governance/writing_conventions.md#按改动选择检查)验证链接与生成来源。数据库、知识合同和命令各有检查入口。
- **交付**　先看[本地验证脚本](../scripts/README.md#本地验证脚本)准备依赖，再按[完整准出及证据](#本地完整准出及证据)记录实际提交和验证范围。

## 分层

| 目录/marker        | 责任                                        |
|--------------------|---------------------------------------------|
| `unit`             | 纯领域、应用决策和进程内组件                |
| `integration`      | PostgreSQL、HTTP client、生命周期与存储边界 |
| `contract`         | 冻结基线、OpenAPI、Schema 和错误矩阵        |
| `security`         | 凭据方向、跨绑定、泄露、部署与公开面        |
| `platform_linux`   | Linux 内核接口与受管宿主运行边界            |
| `platform_windows` | Windows DACL、路径和编码                    |
| `requires_root`    | 实际 root 身份、文件所有权与权限切换        |
| `release`          | 构建后镜像、已部署运行时与专项宿主环境      |

`tests/conftest.py` 为每个节点分配且只分配一个执行类别 marker；平台、权限和发布环境 marker 可另外标注。
`requires_root` 标在实际依赖特权的用例或参数上；整个模块都依赖时才使用模块标记，平台条件继续单独生效。

节点和独立 API 的宿主生命周期用例在 Linux 上运行，实际取得目录锁并核对 Unix 文件权限。消费者发布决策和模型投影恢复使用临时节点身份、冻结文件和模拟消费者，在 Windows 与 Linux 都可执行。目录锁的共享、排他、异常释放及符号链接拒绝由 Linux 文件系统用例验证。
权限元数据与路径词法策略直接验证输入；真实目录绑定、ACL 和跨 UID 可访问性使用对应宿主资源。
仅依赖 POSIX 文件语义的用例按实际能力限定，Linux 专属接口另行限定。
共享构造器放在具名 support
模块，测试模块不得互相导入；support 只定义实际复用的构造器、替身和断言，标准库、pytest 与
产品符号由每个测试模块从真实所有者直接导入。参数化用例涉及 token、认证 Header 或其他凭据
形态时，必须使用
`pytest.param(..., id="<语义标识>")`；收集钩子会在执行及 JUnit 生成前按固定类别拒绝敏感节点 ID，
且错误只报告类别计数，不回显原节点。

## 行为与边界覆盖

- `unit/tasks` 与 `integration/tasks`：观察再规划、预算、取消恢复、来源保护、真实 PostgreSQL 日志及任务生命周期。
- [`unit/plugins`](unit/plugins)：插件管理、同步准入屏障、原轮合同、未结束调用的资源归属、配置 CAS、私有控制绑定及操作回执。
  生命周期所有权测试使用受控传输资源；[控制端点集成用例](unit/plugins/test_configuration_control.py)核验真实 AF_UNIX 通信、
  对端身份、端点权限及实例锁的持有与释放。
- [`integration/plugins`](integration/plugins)：真实 MCP SDK 与受控 HTTP 服务的发现、分页、调用、协议和 Schema 拒绝、权限映射、断线及未知结果不重发。TCP 用例从本机接口选择可绑定的隔离私网 IPv4，可用 `LYRAFLOCK_MCP_ACCEPTANCE_HOST` 显式覆盖；只有未指定地址且环境不提供可用接口时跳过。`LYRAFLOCK_MCP_ACCEPTANCE_PORT` 默认为 `0`，由系统分配端口。测试分别设置插件启动、Schema 校验和调用的时限。超时用例在服务端收到调用后等待，并核对派发次数。目标地址与 TLS 策略另行验证，回环地址不属于 MCP 出站准入范围。
- [完整结果](unit/tasks/test_tool_result_payload.py)、[结果读取](unit/tasks/test_tool_result_access.py)和
  [任务持久化](integration/tasks/test_task_store.py)：完整载荷与默认观察隔离、归属和撤权、分页与超限、重启恢复及会话删除；合法历史读取不依赖当前插件资源。
- [OCR 适配器](unit/plugins/ocr)验证文本、表格与图片问答能力。通用工具执行测试使用只读的合成记录查询和受控 MCP 服务。
- [`unit/knowledge_base`](unit/knowledge_base/README.md)：按检索、阅读、导入、构建、存储、控制和中立数据分别组织能力行为测试；当前合同测试与版本中立测试的分界由该目录说明维护。
- [评测控制生命周期](unit/knowledge_base/evaluation/test_evaluation_control_lifecycle.py)直接核验目录 FD、文件身份与失败回收；
  [Unix 传输集成](integration/knowledge_base/test_posix_unix_stream.py)核验真实长路径往返、重复绑定保护与内核对端身份。
- `unit/host_runtime/knowledge_base`：宿主 launcher、应用运行绑定、容器控制、维护窗口与工作器进程边界。
- [`unit/filesystem`](unit/filesystem)：文件身份与权限元数据策略、可信目录绑定、名字替换及文件操作边界。
- [账本属主策略](unit/storage/test_storage_recovery.py)核验显式委托、发布顺序与失败清理；
  [账本权限集成](integration/storage/test_tombstone_ledger_permissions.py)核验 root 发布后应用身份的真实读取、原子更新及属主保留。
- [部署制品测试](unit/deployment/artifacts)覆盖 wheel、镜像构建输入、离线资产命令、标准包和产品发行。
- `unit/business_workbench` 与 `integration/business_workbench`：工作台账号、组织与资料授权、同源 HTTP、
  PostgreSQL 会话创建、写入、清理、实例轮换和重启恢复。[账户事务](integration/business_workbench/test_account_transactions.py)
  验证会话截止、续期、撤销及并发写入。
  [OCR 服务决策](unit/business_workbench/test_ocr_service.py)使用真实插件管理器和受控 HTTP 传输，
  在账号与存储接口处提供所需事实，验证调用前授权、结果采用前复核、绑定漂移、关闭交接及启动接续，无需数据库或删除账本。
  [OCR 存储生命周期](integration/business_workbench/test_ocr_store.py)使用真实 PostgreSQL 验证队列、额度与恢复，
  [HTTP 贯通](integration/business_workbench/test_ocr_http.py)验证路由、账号、插件与存储共同运行。
- [接口快照](contract/test_contract_snapshots.py)核对生成合同。[严格结构测试](contract/test_wire_schema_strictness.py)检查输入约束。
- `unit/runtime/test_edge_security_*` 与 `security/test_deploy_container_files.py`：边缘策略、PKI、
  ACL/systemd 时序、容器身份和 TLS 挂载合同；正式宿主状态仍需动态证据。
- 当前业务 Store 测试只构造统一清单选择的当前 Schema；非当前数据库仅作为失败关闭负向输入，不进入
  业务行读取或状态发布。

## 时间与覆盖率

- 异步用例统一使用根级 `anyio_backend` fixture 选择 asyncio，与产品任务和连接池共用同一运行后端；
  宿主安装的其他异步后端不会增加无关测试维度。数据库池仍由每个用例显式启动和关闭，不跨事件循环复用。
- 普通单用例硬超时 30 秒。pytest-timeout 支持 SIGALRM 时使用 `signal`，否则使用 `thread`；
  实际拥有 `SIGALRM/ITIMER_REAL` 的 deadline 所有权测试显式使用 `thread`，避免框架占用被测 timer。
- 业务决策测试优先使用注入时钟、随机源、内存 HTTP 和内存仓储；持久化边界使用显式绑定的隔离 PostgreSQL。文件锁、截止时间及进程生命周期
  等边界测试在目标平台使用受控真实资源和有界等待；常规测试不依赖业务外网。
- `LYRAFLOCK_TEST_POSTGRES_BINDINGS` 指向私密的 `lyraflock-postgres-tests-v2` 清单，其 `resources.database` 与
  `resources.exclusive_cluster` 分别按 `main`、`gw0` 等真实 worker 名登记，缺少用途或 worker 直接失败。
  GitHub 托管准出由命名 worker `main` 消费这两种绑定，`portable` 同时执行无 PostgreSQL 依赖的普通用例。
  同一次 pytest 调用汇总两组的 JUnit 结果、分支覆盖率、资源报告和数据库准备计时。
  绑定在每个 worker 会话内读取并核验一次，包含真实私密文件权限检查；固定职责配置以不可变值复用。
  测试用途须联合核对绑定清单、测试库名、专用代次和真实集群身份。实例名称只起标识作用。
  数据库级用例使用 `postgres_test_databases`，可以共用集群中的不同数据库，只需职责文件与集群标识，
  不要求服务器 PGDATA，也不执行集群检查点。默认写入确定的正常容量样本，容量边界用例自行覆盖，
  业务断言不依赖测试宿主的磁盘水位。WAL 退休、评测物理清理和全量物理备份使用
  `postgres_exclusive_cluster_databases` 与 `postgres_exclusive_cluster_binding`，不能沿用普通数据库绑定。
  数据库级授权测试保留完整角色配置，包括备份角色的数据库读取身份；该角色仍为 `NOREPLICATION`，
  迁移和维护角色也不取得 `pg_checkpoint`。角色名称不决定资源用途，物理能力只由独占集群绑定交付。
  独占资源另登记真实 `pgdata_volume` 和可为空的 `backup_tools_file`；不可与任何其他用途或 worker 共享
  集群标识、服务端点或 PGDATA。每个物理用例在重建 Schema 前查询实际集群标识、数据库闭集与其他客户端，
  并将 SQL 返回的标识及控制格式版本与 PGDATA 的只读控制文件头核对。用例不得自行取固定 worker 的路径。
  数据库级用例按所选安装类型建立运行域和运维域，角色来源见[PostgreSQL 角色定义](../src/agent_contracts/deployment/postgres_roles.py)。
  自动准备的普通数据库在清单中登记 `template_container`，使用前核对容器映射端口、集群标识和库所有者。
  普通库的数据目录使用容器专属的 1 GiB 内存文件系统，随容器停止释放。独占集群的数据目录绑定宿主磁盘，供检查点、物理备份和恢复验证。
  每个 worker 首次使用一种部署类型时，从 `template0` 建立独立空库，由原迁移角色执行正式安装、授权和发布，
  随即关闭模板的连接入口。
  每例从模板复制原生结构、角色权限、注释、序列和初始行。管理连接在同一事务中设置数据库级连接权限并交换库名，
  迁移角色刷新容量采样，各职责连接池继续使用清单中的库名。交换失败会回滚，模板在会话结束时回收。
  只提供角色配置的外部数据库仍逐例执行正式安装。
  独占集群用例固定使用 `workbench`，不消费目录的部署类型选择。直接使用绑定的用例按断言目标准备资源。
  各用例不复用数据库业务状态或跨事件循环连接；同一测试参数化覆盖内存和 PostgreSQL 时，内存分支不初始化数据库。
  测试迁移角色仅额外获得 `pg_control_system()` 的执行权限；物理资源的迁移角色还需要 `pg_checkpoint`。
  数据库级服务自行周期执行检查点，测试夹具不控制同集群其他数据库的检查点。
  隔离物理备份使用已登记同机 `maintenance_local` 目的，清单标记 `maintenance_only=true`；
  资源隔离仍由独占集群绑定证明，本地测试产物不计作异机备份证据。
- PostgreSQL 验证分为三种具体方式，报告按数据库级与独占集群级分别记账；收集成功与 skip 不代表实际执行：

  | 测试方式 | 资源来源与边界 | 实际验证内容 |
  | --- | --- | --- |
  | 数据库级事务及权限 | 每个 worker 独立数据库，可共享服务器；业务和迁移连接使用各自的数据库角色 | Schema、业务事务、职责授权与跨连接行为 |
  | 已绑定独占集群的物理测试 | `resources.exclusive_cluster` 提供每个 worker 独占的服务器、PGDATA 与备份客户端 | WAL 退休、物理删除及真实全量备份恢复 |
  | 全新集群安装 | `test_application_postgres_installation.py` 用正式安装器创建自有临时 Docker 集群；需 Linux root、显式 `LYRAFLOCK_TEST_PG_INSTALL_PORT` 与私有 pytest 基目录 | 空目录首装、受保护实例冲突拒绝、角色凭据、代次准备及发布、重复首装拒绝 |

  全新安装用例不消费前两类预建绑定，明确标记 `requires_root` 与 `requires_postgres_cluster`，由专项环境执行；
  不把普通完整测试中的 skip 记为首装通过。清理按身份核对本轮容器、随容器回收的匿名卷和网络，失败输入保留供诊断。
  知识库 `pg18` 首装夹具属于数据库级验证，使用 `LYRAFLOCK_KB_A_POSTGRES_DSN` 或
  `LYRAFLOCK_KB_A_POSTGRES_SECRET_ROOT`；二者均未设置时跳过，已设置时必须绑定新的空数据库，不能复用已安装 Schema 的数据库。
- GitHub 托管 Linux 准出分别准备数据库级与物理级 PostgreSQL 服务，物理服务单独登记 PGDATA 和备份客户端；
  测试镜像按应用供应链锁与部署合同核对仓库及平台摘要，知识库控制库独立选版。准出结束后回收本轮容器及其匿名卷，再移除网络。
  启动失败保留原始异常，资源回收不改写既有失败码；容器和网络分别尝试回收，清理未完成时明确报告。
- CI 将节点分成互斥的两组。`ci-root` 运行带 `requires_root` 标记且排除真实 PostgreSQL 与 `release` 的节点，`ci-user` 将其余节点按 PostgreSQL 依赖分给同一 runner 上的两个普通 worker。
  特权阶段在 `/var/lib` 下由 root 新建唯一测试根，整条父链保持 root 独占，不修改 runner 家目录权限；
  `ci_privileged.py` 在其中复制官方解释器和本轮已安装依赖，建立可供降权进程只读的独立运行环境，
  不更改原资产或缓存的字节和权限。当前项目映射仍指向同一已核验源码，pytest 材料另放在私有目录中。
  `sudo env` 显式传递 `PYTHONDONTWRITEBYTECODE=1`，根进程另带 `-B`，避免子进程改写官方解释器缓存。
  JUnit 和覆盖率证据位于独立证据目录，归还普通 runner 后即回收本轮特权测试根；
  回收前核对根目录的设备号、inode 和所有者；身份变化时拒绝删除，清理失败报告并保留剩余现场，既有测试失败仍优先保留。
  同时依赖 root 与 PostgreSQL，或依赖授权 Docker 安装、systemd、固定安装解释器等专项环境的节点，
  保留原环境条件和 skip 结果，须在对应环境补充实际验证；普通阶段通过不能证明这些边界已执行。
- 完整准出的普通与特权 pytest 使用 `--assert=plain`，直接执行 Python 断言，省去收集时为失败诊断进行的
  AST 重写。失败仍保留显式断言消息、源码位置与 traceback；需要自动展开表达式中间值时，按失败节点
  手工运行默认断言模式的 pytest。入口清除 `PYTHONOPTIMIZE`，确保断言实际执行；JUnit、资源结果和覆盖率照常记录。
- pytest 的 `--durations=40 --durations-min=0.25` 显示慢阶段及慢子用例。JUnit testcase 的 `time` 汇总父节点的
  `setup + call + teardown`，其中已包含子用例执行时间。收集、导入、工具启动与整轮耗时另外观察，强制终止不产生完成证据。
- GitHub 托管验收由一个验证任务执行完整准出，普通 pytest 按原收集顺序执行所选集合；
  特权与普通 pytest 的覆盖率在同轮合并，再校验分支覆盖率报告的完整性。验证摘要记录本次各阶段和整轮耗时，
  未执行或无法取得的阶段耗时保留为空。分项已包含在整轮总时长内，不能再次相加；独立报告任务只发布受控验收结论。
  PostgreSQL 按实际准备步骤汇总次数、总耗时和最长耗时。托管普通库分别记录模板安装发布与每例还原，还原包含容量采样刷新。
  原地重建的数据库分别记录清理连接、Schema 删除和安装发布，独占集群另计检查点。安装发布包含事务连接、授权和容量初始化。
- 超时应沿实际等待、重复初始化、解析或资源回收定位，用行为与操作次数验证修复。
  不降低密钥强度、删边界断言、拆参数化或放宽阈值来隐藏成本，也不在单个职责内增加并发或无限重试掩盖问题。
- [任务内存仓储](unit/tasks/support.py)按任务、步骤和完整观察 JSON 缓存不可变来源绑定；正文变化或损坏时
  重验合同，每次读取核对归属和轮次，授权用例逐次核权。缓存随仓储释放，不保存允许结论。
  任务卡片、补答、模型轮次及 [PostgreSQL 日志夹具](integration/tasks/support.py)复用
  固定合同序列化器，每次独立编码；相关断言独立解码并核验模型返回、持久观察、私有快照和历史绑定，
  不共享可修改的嵌套对象。
- [离线评测夹具](unit/knowledge_base/evaluation/_evaluation_dataset_test_support.py)
  复用样本与证据字节，按完整输入、资料性质和对照家族有界缓存清单；故障注入独立解码，每次加载重核结构、
  身份与资格，不共享可修改对象或通过结论。
- [HTTP 错误边界](unit/runtime/test_http_boundary.py)通过同一事件循环内的 ASGI transport 驱动真实应用；
  [健康与生命周期](unit/runtime/test_health.py)用例按需显式进入应用 lifespan，使请求与登记资源共用事件循环。
  同步会话用例通过 `with TestClient(...)` 管理应用启动和关闭。客户端和服务不跨用例共享。
  SSE、权限拒绝、分页、幂等和错误响应逐请求核验认证、状态变化及观测结果。
  [进度上限场景](integration/tasks/test_progress.py)通过仓储派发父步骤，在同一 PostgreSQL 事务中批量写入
  后续历史及对应修订。应用用例核对进度截断和双向分页，再通过仓储记录迟到回执并核对续读游标。
  [会话限流场景](unit/conversation/test_api_protocol.py)注入小配额，顺序执行真实消息受理及 PostgreSQL 事务，
  核对超额请求的拒绝响应、错误体与 `Retry-After`。真实日志事务、授权检查和结果投影由对应场景验证。
- [候选 wheel 夹具](unit/deployment/artifacts/_candidate_wheel_test_support.py)默认打包真实的包初始化文件和部署目录合同，
  用于验证 ZIP 路径、显式目录、文件祖先冲突、安装身份及目录派生。需要安装实现或业务资源时，夹具按项目的 wheel 包声明收集源码和数据。
  两种样本均使用当前发行版本，实际读取器核对 RECORD 和各处登记的 wheel 摘要。
- [隔离安装与预检](unit/deployment/artifacts/test_candidate_wheel.py)在独立解释器中运行。实际安装核对已安装字节，从迁移后的目录加载工作台角色。
  只读预检在空环境中从候选 wheel 读取核心包，从项目声明的目录加载角色，并核对环境内容保持一致。
- 完整验证的 `full` 模式生成并检查 Python 分支覆盖率；`none` 只关闭覆盖率采集和报告检查，
  两者不决定是否需要数据库。测试资源由 `-TestResourceProfile all|portable` 独立选择；
  相同资源配置下，覆盖率开关不改变 Python 与前端行为测试集合。`none` 不能作为覆盖率证据。
- 覆盖率只兜底，每个安全不变量和失败分支仍需明确行为断言。执行器的并发、插件加载、缓存与顺序
  见[本地验证脚本](../scripts/README.md#本地验证脚本)。

## 验证阶梯

按改动涉及的行为选取下列范围；跨模块影响和发布验收再使用全量入口。

```powershell
uv run python -B -m pytest -q tests/contract tests/unit/runtime/test_http_boundary.py
uv run python -B -m pytest -q tests/unit/business_workbench tests/integration/business_workbench
uv run python -B -m pytest -q tests/unit/knowledge_base/storage/test_postgres_baseline_resources.py tests/unit/knowledge_base/storage/test_postgres_migration_identity.py tests/unit/knowledge_base/governance/test_database_migration_binding.py
uv run python -B -m pytest -q --durations=20
```

## 本地完整准出及证据

日常改动按受影响行为选择定向检查；文档调整优先核对链接、生成来源和契约一致性，
修改运行或平台边界时扩大到相应测试。完整发布验收使用 `scripts/validate_local.ps1`，
参数和离线准备方式见[脚本文档](../scripts/README.md#本地验证脚本)。

`validation-summary.json` v3 记录检查结果、开始时的提交身份、受跟踪工作树状态、平台、工具链、覆盖率模式
及 `duration_ms`；`frontend-stages.json` 按实际执行的安装、构建和测试记录阶段耗时。
跳过的阶段按跳过记录，与实际耗时为零的执行分开统计。skip、xfail、测试通过及资产准备成功分别记账。
结束时重新核对固定仓库的提交与受跟踪源码差异，包括被索引隐藏标志跳过的内容；初始脏树可验证，前后身份不一致则失败，摘要仍保留开始时的提交，且不改写原索引或暂存内容。

首次完整发布验收比较同一干净基线的 Windows 与目标 Linux 结果：Windows 包括真实 `platform_windows`
边界、完整后端回归、Python 分支覆盖率及前端构建和行为测试；Linux 结合真实 PG、POSIX 边界和现场业务证据。
已有同一干净提交的完整覆盖率证据时，额外的本地 Linux 复验可用 `-TestCoverageMode none`；
GitHub 托管验证固定使用 `full`，在同一验证任务中合并特权与普通测试的覆盖率数据。
JUnit 节点、执行状态及覆盖率报告放在仓库外证据目录比较；跳过原因从对应执行阶段的原始报告核对，
CI 检查点只保留跳过状态。一端的 skip 不证明另一端已经执行。
局部验证报告明确其实际范围，不据此宣称完整发布通过。

完整回归之后的局部修复按影响面增量验证，不为每次提交重复双平台全量测试。交付记录绑定已验证基线、
最终提交、两者差异及复用范围；平台专用修复在对应平台验证，合同或跨平台行为变化才扩大范围。
最终制品仍从干净提交构建并核对身份，增量通过不能改写为该提交重新执行了完整回归。

物理备份与未发布恢复采用 POSIX 私有目录和真实容器客户端，属于 Linux 验证范围；必须显式绑定
当前 worker 的 `resources.exclusive_cluster` 及其中的 `backup_tools_file`。备份结果必须匹配这份绑定的
集群标识，不使用另一个全局客户端清单。完整备份和恢复只执行一次真实物理链；发布后故障清理
使用小型合成输入，不能替代真实 WAL 与恢复证据。物理备份材料在用例结束时删除且不进入 CI 报告包，归档、加密及内容拒绝边界仍在双平台执行。

目标环境应另行验收站点、TLS、存储、模型和工具，记录实测范围与跳过的项目。持续集成触发条件和
源码身份核对见[脚本文档](../scripts/README.md#github-actions-与提交身份)。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[contract/](contract)**
  - [\_\_init\_\_.py](contract/__init__.py) — 接口快照与结构约束测试包。
  - [test\_contract\_snapshots.py](contract/test_contract_snapshots.py) — 公开 OpenAPI/JSON Schema、工具快照和外部 wire 引用的生成闭包与漂移测试。
  - [test\_conversation\_output.py](contract/test_conversation_output.py) — 校验工作台历史、回答和展示卡片的输出边界。
  - [test\_wire\_schema\_strictness.py](contract/test_wire_schema_strictness.py) — 验证工作台输入与回答流的严格字段类型。
- **[fixtures/](fixtures)**
  - **[agent\_quality/](fixtures/agent_quality)**
    - [corpus.json](fixtures/agent_quality/corpus.json) — 智能体验收使用的合成资料。A-D 为文档样本标识，运行时另行生成来源引用。records\_fixture 表示独立受控的 MCP 结果。D 已授权但未发布，用于单独验证发布限制。
- **[integration/](integration)**
  - **[business\_workbench/](integration/business_workbench)**
    - [parallel\_support.py](integration/business_workbench/parallel_support.py) — 跨用户、协作与恢复测试只复用本地工作台初始化和身份边界，不替换任务或存储。
    - [test\_account\_schema\_transactions.py](integration/business_workbench/test_account_schema_transactions.py) — 验证账户域启动核验迁移登记与实际结构，重开与事务失败不改写既有身份。
    - [test\_account\_transactions.py](integration/business_workbench/test_account_transactions.py) — 用真实 PostgreSQL 验证会话时间、登录预算和操作身份绑定的事务边界。
    - [test\_agent\_api.py](integration/business_workbench/test_agent_api.py) — 通过真实 HTTP 会话和应用 PostgreSQL 验证新旧任务协议、草稿隔离及切换。
    - [test\_api.py](integration/business_workbench/test_api.py) — 业务工作台同源传输边界与 PostgreSQL 会话闭环集成测试。
    - [test\_auto\_collaboration.py](integration/business_workbench/test_auto_collaboration.py) — 自动规划和任务调度共同使用真实会话、工作台成员及持久化操作记录。
    - [test\_collaboration.py](integration/business_workbench/test_collaboration.py) — 工作台通过真实登录、消息租约、PostgreSQL 和任务执行器验证协作图。
    - [test\_mcp\_preferences.py](integration/business_workbench/test_mcp_preferences.py) — 个人服务选择按当前会话保存；真实 PostgreSQL 验证并发、身份隔离。
    - [test\_ocr\_http.py](integration/business_workbench/test_ocr_http.py) — 真实数据库、PluginManager 和 HTTP 路由贯通；模型响应和入口身份使用合成数据。
    - [test\_ocr\_store.py](integration/business_workbench/test_ocr_store.py) — 用 PostgreSQL 验证 OCR 批次、额度、消费者接管及删除账本恢复。
    - [test\_operation\_origin\_handoff.py](integration/business_workbench/test_operation_origin_handoff.py) — 核对本地授权候选与权威受理分属两个存储时，拒绝、响应丢失和修订重提的身份流转。
    - [test\_parallel\_api.py](integration/business_workbench/test_parallel_api.py) — 验证同会话四任务、跨窗口幂等、逆序归位、单项取消及多项待答跨重启恢复。
    - [test\_plugin\_configuration.py](integration/business_workbench/test_plugin_configuration.py) — 真实实例策略存储与管理员接口；并发修订和授权失败不能覆盖已有配置。
    - [test\_upload\_handoff.py](integration/business_workbench/test_upload_handoff.py) — 使用真实暂存包和应用数据库验证交接；知识控制端口由替身提供原操作事实。
    - [test\_upload\_http.py](integration/business_workbench/test_upload_http.py) — 通过工作台 HTTP 入口核对上传重连、控制面受理、访问修订与来源隔离。
    - [test\_upload\_inbox\_cleanup.py](integration/business_workbench/test_upload_inbox_cleanup.py) — 核对工作台导入副本的范围清理、内容身份与中断后回读。
    - [test\_upload\_maintenance.py](integration/business_workbench/test_upload_maintenance.py) — 原生维护使用真实暂存事务和文件，验证原范围清除、独立回读及中断后的同一身份续接。
    - [test\_upload\_receiving.py](integration/business_workbench/test_upload_receiving.py) — 使用真实上传账本和暂存文件验证接收、发布租约、取消及清理恢复。
    - [test\_upload\_store.py](integration/business_workbench/test_upload_store.py) — 使用 PostgreSQL 和真实原件验证上传登记、幂等交接、配额、到期恢复和事务回滚。
    - [test\_workbench\_model\_configuration.py](integration/business_workbench/test_workbench_model_configuration.py) — 工作台真实账户授权及模型配置 HTTP 合同。
    - [workbench\_api\_support.py](integration/business_workbench/workbench_api_support.py) — 真实工作台 HTTP 与账户 PostgreSQL 的共享组合；外部模型及知识问答执行显式隔离。
  - **[knowledge\_base/](integration/knowledge_base)**
    - **[storage/](integration/knowledge_base/storage)**
      - [conftest.py](integration/knowledge_base/storage/conftest.py) — 在 storage 测试目录内唯一执行 PG18 首次安装并共享 session fixture。
      - [postgres\_analysis\_test\_support.py](integration/knowledge_base/storage/postgres_analysis_test_support.py) — 共享已解析资料与空间夹具；仅构造旅程开始前的合成目录，运行中状态必须经真实用例推进。
      - [postgres\_catalog\_test\_support.py](integration/knowledge_base/storage/postgres_catalog_test_support.py) — 知识 PostgreSQL 回归共享的合成目录夹具及真实控制函数调用，不提供测试用例。
      - [postgres\_integration\_support.py](integration/knowledge_base/storage/postgres_integration_support.py) — 同目录 PostgreSQL 集成测试共享的 harness 与角色凭据连接器。
      - [publication\_execution\_support.py](integration/knowledge_base/storage/publication_execution_support.py) — 发布旅程的确定性外部边界；控制、构建、封存、授权及事务使用实际实现。
      - [publication\_import\_support.py](integration/knowledge_base/storage/publication_import_support.py) — 上传旅程的扫描、解析和宿主文件边界替身；导入编排、目录提交及阶段事件使用真实实现。
      - [test\_conversation\_creation.py](integration/knowledge_base/storage/test_conversation_creation.py) — 真实空间目录与会话库的创建闭环；一次数据库准备覆盖缺失、空空间和规范范围回读。
      - [test\_postgres\_descriptions.py](integration/knowledge_base/storage/test_postgres_descriptions.py) — 在共享真实 PostgreSQL 空库安装后验证说明覆盖、结构身份与原子发布。
      - [test\_postgres\_evaluation\_catalog.py](integration/knowledge_base/storage/test_postgres_evaluation_catalog.py) — 题集、可选资料及构建最近检查由同一真实目录授权与分页规则投影。
      - [test\_postgres\_import\_retry.py](integration/knowledge_base/storage/test_postgres_import_retry.py) — 原包重试的授权投影、分页及并发受理由真实 PostgreSQL 函数裁决。
      - [test\_postgres\_integration.py](integration/knowledge_base/storage/test_postgres_integration.py) — 在显式 PostgreSQL 18 空库验证建库基线、最小权限边界和共享首次安装 fixture。
      - [test\_postgres\_publication.py](integration/knowledge_base/storage/test_postgres_publication.py) — 使用独占 PostgreSQL 的真实函数验证发布草稿、授权、修订和进度查询。
      - [test\_postgres\_read\_scope\_lifecycle.py](integration/knowledge_base/storage/test_postgres_read_scope_lifecycle.py) — 在 PostgreSQL 18 验证共享 session 库上的只读 scope 连接与事务生命周期。
      - [test\_publication\_http\_journey.py](integration/knowledge_base/storage/test_publication_http_journey.py) — 真实 HTTP、两个独占 PostgreSQL 与后台接续的模拟发布旅程。
    - [test\_posix\_unix\_stream.py](integration/knowledge_base/test_posix_unix_stream.py) — Linux 真实 AF\_UNIX 长路径、重复绑定保护与内核对端身份。
    - [test\_private\_document.py](integration/knowledge_base/test_private_document.py) — 私有文档通过实际隔离进程保留原文及其所属位置。
  - **[plugins/](integration/plugins)**
    - [test\_mcp\_http.py](integration/plugins/test_mcp_http.py) — MCP 的真实 TCP 分页、超时与订阅测试；使用本机隔离私网，不替换客户端传输。
    - [test\_mcp\_logging.py](integration/plugins/test_mcp_logging.py) — 真实 SDK 接收远端可控文本时，经正式日志边界仅保留安全事件。
    - [test\_mcp\_sdk.py](integration/plugins/test_mcp_sdk.py) — 使用真实 SDK 服务和 Streamable HTTP ASGI 传输验证插件协议与资源边界。
    - [test\_mcp\_v2\_sdk.py](integration/plugins/test_mcp_v2_sdk.py) — 真实 SDK 与合成 HTTP 服务验证通用 MCP 合同；不访问公网或读取机器凭据。
    - [test\_service\_chat.py](integration/plugins/test_service_chat.py) — 通用资料服务合成结果穿过真实消息、任务、PostgreSQL、引用和计算链，不访问合成服务。
    - [test\_transitions.py](integration/plugins/test_transitions.py) — Linux 插件登记的真实文件发布与中断恢复；数据库 CAS 由 PostgreSQL 集成用例另外验证。
  - **[storage/](integration/storage)**
    - [test\_application\_descriptions.py](integration/storage/test_application_descriptions.py) — 在已安装的 PostgreSQL 上验证各应用域的原生说明发布、独立读回与 CLI 身份绑定。
    - [test\_application\_postgres\_installation.py](integration/storage/test_application_postgres_installation.py) — 显式启用的 Linux 首装验收：独立临时集群通过正式入口生成工作台绑定和 Schema。
    - [test\_conversation\_audit.py](integration/storage/test_conversation_audit.py) — 工作台会话审计持久化、脱敏和事务不变量测试。
    - [test\_conversation\_deletion\_journal.py](integration/storage/test_conversation_deletion_journal.py) — 真实 PostgreSQL、认证外部账本与受控故障的回收和恢复一致性。
    - [test\_conversation\_record\_integrity.py](integration/storage/test_conversation_record_integrity.py) — 核对会话仓储的结构指纹、时间关系及恢复记录的版本化载荷。
    - [test\_evaluation\_postgres\_staging.py](integration/storage/test_evaluation_postgres_staging.py) — 评测内部历史使用真实PG清理；宿主Secret交付不能以实例后缀替代登记。
    - [test\_postgres\_conversation\_operations.py](integration/storage/test_postgres_conversation_operations.py) — 验证 PostgreSQL 会话的归属、分页、消息幂等与容量，以及附件和持久记录的恢复校验。
    - [test\_postgres\_erasure.py](integration/storage/test_postgres_erasure.py) — 实际关系与WAL目录回读，证明普通DELETE尚未满足物理退休合同。
    - [test\_postgres\_recovery\_governance.py](integration/storage/test_postgres_recovery_governance.py) — 恢复候选必须重放当前外部事实，运行身份在整个恢复窗口无法提前读取。
    - [test\_postgres\_request\_governance.py](integration/storage/test_postgres_request_governance.py) — 用真实 PostgreSQL 验证请求治理的锁、目录、约束与租约事实。
    - [test\_postgres\_runtime.py](integration/storage/test_postgres_runtime.py) — 在 PostgreSQL 上验证连接身份、业务与迁移事务回滚、锁竞争和角色权限。
    - [test\_storage\_capacity\_and\_maintenance.py](integration/storage/test_storage_capacity_and_maintenance.py) — 用正式应用数据库验证容量采样、写入限额和到期清理。
    - [test\_storage\_generation.py](integration/storage/test_storage_generation.py) — 用 PostgreSQL 验证代次发布的来源绑定、双账本、未发布状态与提交结果对账。
    - [test\_tombstone\_ledger\_permissions.py](integration/storage/test_tombstone_ledger_permissions.py) — Linux root 发布与应用身份更新私密账本的真实权限边界。
  - **[tasks/](integration/tasks)**
    - [conftest.py](integration/tasks/conftest.py) — 任务持久测试统一使用 asyncio；真实 PostgreSQL fixture 与测试共享事件循环。
    - [message\_projection\_support.py](integration/tasks/message_projection_support.py) — 真实消息投影集成场景的资料模型、授权与共享数据库构造器。
    - [row\_support.py](integration/tasks/row_support.py) — 真实 PG 测试的非空行断言，避免 Optional 被静态或运行时静默忽略。
    - [support.py](integration/tasks/support.py) — 任务 PostgreSQL 测试共用真实连接、受理值和可控日志构造器；不聚合导出测试模块。
    - [test\_agent\_directory.py](integration/tasks/test_agent_directory.py) — 在实际应用角色和 PostgreSQL 事务中验证智能体分区、版本、使用及并发语义。
    - [test\_answer\_stream.py](integration/tasks/test_answer_stream.py) — 真实 PostgreSQL 草稿事务、重开续读、回收游标和迟到输出拒绝。
    - [test\_conversation\_agreement\_index.py](integration/tasks/test_conversation_agreement_index.py) — 真实 PostgreSQL 的会话首次建索引、逻辑顺序、重放及会话删除边界。
    - [test\_conversation\_citations.py](integration/tasks/test_conversation_citations.py) — 会话引用入口仅投影当前任务原引用，使用真实 PostgreSQL 及任务执行链。
    - [test\_conversation\_tasks.py](integration/tasks/test_conversation_tasks.py) — 真实 PostgreSQL 会话受理连到统一任务核心，核答案单 owner 与多轮实际结果回读。
    - [test\_conversation\_titles.py](integration/tasks/test_conversation_titles.py) — 首问消息事务确定会话标题；模型只负责任务结果和补充问题。
    - [test\_execution\_identity.py](integration/tasks/test_execution_identity.py) — 真实任务 PostgreSQL 持久委托的重启、前台重登与 CAS 上限；模型使用受控一步输出。
    - [test\_foreground\_control.py](integration/tasks/test_foreground_control.py) — 真实会话事务验证前台替换、晚到执行和固定新轮回执。
    - [test\_http\_response\_contract.py](integration/tasks/test_http_response_contract.py) — 工作台任务列表与缺失会话的 HTTP 边界。
    - [test\_input\_transactions.py](integration/tasks/test_input_transactions.py) — Postgres 补答的 CAS、消息与后续执行轮必须作为一个持久事务。
    - [test\_knowledge\_admission.py](integration/tasks/test_knowledge_admission.py) — 消息和任务的默认空间、显式缩小、关闭检索及重传在真实 PostgreSQL 中冻结。
    - [test\_local\_observation\_commit.py](integration/tasks/test_local_observation_commit.py) — 本地 task.observe 走同一原生 PostgreSQL journal，恢复复用已采用结果且不重派发。
    - [test\_message\_projection.py](integration/tasks/test_message_projection.py) — 真实 PostgreSQL 消息回答、幂等、SSE 及永久删除必须共享原轮次授权。
    - [test\_model\_configuration\_revisions.py](integration/tasks/test_model_configuration_revisions.py) — 真实 PostgreSQL 验证完整策略追加、并发比较和历史恢复。
    - [test\_model\_recovery.py](integration/tasks/test_model_recovery.py) — 真实 PostgreSQL journal 验证原生模型派发与任务恢复边界。
    - [test\_named\_catalog.py](integration/tasks/test_named_catalog.py) — 具名文件目录沿真实任务执行、PostgreSQL 保存和结果读取保持原文件授权边界。
    - [test\_native\_runtime.py](integration/tasks/test_native_runtime.py) — 真实 PostgreSQL 上核对原生执行、完整批次恢复和取消后的迟到结果拒绝。
    - [test\_observation\_receipt\_integrity.py](integration/tasks/test_observation_receipt_integrity.py) — 回读收据必须与真实原日志、任务执行层和继承来源范围闭合。
    - [test\_postgres\_core.py](integration/tasks/test_postgres_core.py) — 真实 PostgreSQL 验证会话/任务原子性、并发准入、游标和撤权；不运行模型。
    - [test\_postgres\_deletion\_journal.py](integration/tasks/test_postgres_deletion_journal.py) — 外部删除账本必须先于 PostgreSQL 清理提交，文件锁与数据库锁顺序固定。
    - [test\_progress.py](integration/tasks/test_progress.py) — 通过 PostgreSQL 核对任务进度、轮次分页、授权与过程计量。
    - [test\_schema\_worker.py](integration/tasks/test_schema_worker.py) — Linux 外部 Schema 的实际隔离、方言及资源截止；不以线程超时替代进程回收。
    - [test\_selected\_history.py](integration/tasks/test_selected_history.py) — 资料切换沿真实 PostgreSQL 会话、任务和模型上下文验证，目录名称授权由测试端口提供。
    - [test\_selected\_source\_authorization.py](integration/tasks/test_selected_source_authorization.py) — 显式选件在受理及恢复前重核；没有读取观察也不能启动越权模型任务。
    - [test\_submission\_projection\_recovery.py](integration/tasks/test_submission_projection_recovery.py) — 已受理任务在回执准备失败后，通过原提交查询恢复消息而不重新执行。
    - [test\_task\_history.py](integration/tasks/test_task_history.py) — 真实 PostgreSQL 历史读取在选件、当前权限与同版本正文之间保持一致，不运行模型。
    - [test\_task\_json\_values.py](integration/tasks/test_task_json_values.py) — 原生模型轮次及任务元数据在真实 PostgreSQL 中保真，非法 JSON 不能推进事务。
    - [test\_task\_lifecycle.py](integration/tasks/test_task_lifecycle.py) — 任务软删除竞争、保留期和永久资料删除使用真实 PostgreSQL 与产品事务。
    - [test\_task\_record\_validation.py](integration/tasks/test_task_record_validation.py) — 从受理到撤权复核任务、执行轮和步骤，核对损坏原因以及复核后的原始记录。
    - [test\_task\_repair.py](integration/tasks/test_task_repair.py) — 原生运行时将工具拒绝作为有限反馈，并严格共享受理时冻结的资源预算。
    - [test\_task\_store.py](integration/tasks/test_task_store.py) — 以小型真实 PostgreSQL 验证任务事务、竞争、恢复和正文归属，不运行模型或外部服务。
  - [\_\_init\_\_.py](integration/__init__.py) — 跨组件和真实基础设施边界集成测试包。
- **[security/](security)**
  - [\_\_init\_\_.py](security/__init__.py) — 使安全测试辅助模块可通过 `tests.security.*` 导入，不定义安全策略或测试用例。
  - [shell\_probe.py](security/shell_probe.py) — 安全测试 shell 能力探测工具。
  - [test\_deploy\_container\_files.py](security/test_deploy_container_files.py) — Compose、Dockerfile、Caddy、Secret 挂载、运行身份与 CI 容器发布闭包测试。
  - [test\_deploy\_startup\_files.py](security/test_deploy_startup_files.py) — Windows 本地启动委托与原生失败码传播。
  - [test\_linux\_gateway\_entrypoint.py](security/test_linux_gateway_entrypoint.py) — 网关 POSIX 启动入口运行时安全合同测试。
  - [test\_sensitive\_boundaries.py](security/test_sensitive_boundaries.py) — 紧凑验证仓库凭据专扫的高置信边界。
- **[unit/](unit)**
  - **[agent\_contracts/](unit/agent_contracts)**
    - **[knowledge/](unit/agent_contracts/knowledge)**
      - [test\_query\_contracts.py](unit/agent_contracts/knowledge/test_query_contracts.py) — 验证会话知识范围、一次请求身份与新旧成员访问快照不能扩大权限或复用旧时效。
      - [test\_reauthorization\_contracts.py](unit/agent_contracts/knowledge/test_reauthorization_contracts.py) — 提交前重验已绑定材料；同版恢复重验原持久化材料，且区分内容与单元身份。
  - **[agent\_runtime/](unit/agent_runtime)**
    - [test\_context.py](unit/agent_runtime/test_context.py) — 大工具批次投影、原文回读、数值不变和私有续接隔离。
    - [test\_execution\_recovery.py](unit/agent_runtime/test_execution_recovery.py) — 验证完整批次落库、结果复用、未知外呼安全及独立委派生命周期。
    - [test\_model\_protocol.py](unit/agent_runtime/test_model_protocol.py) — 验证原生多轮批次关联、续接隔离及持久消息的恢复语义。
  - **[answers/](unit/answers)**
    - [test\_checks.py](unit/answers/test_checks.py) — 普通核查事项与其逐字出处、当前主体和未核范围。
    - [test\_document\_requirements.py](unit/answers/test_document_requirements.py) — 用户原句、重写及实际可读文档的同一组可复核约束。
    - [test\_material\_delivery.py](unit/answers/test_material_delivery.py) — 以受信补答和完整读取回执交付阶段成果，不根据话术强制索件。
    - [test\_ocr\_quantities.py](unit/answers/test_ocr_quantities.py) — 核对 OCR 的制表符表格能否同时支持行名与显式列名，并拒绝跨行借值。
    - [test\_quantities.py](unit/answers/test_quantities.py) — 数量转述、引文和派生值按实际引用组与完整指标核对。
    - [test\_source\_scope.py](unit/answers/test_source_scope.py) — 同会话历史回读保持授权、消息顺序和原字段。
    - [test\_table\_evidence.py](unit/answers/test_table_evidence.py) — 同一条读取回执的行、列、值和坐标。
    - [test\_visual\_evidence.py](unit/answers/test_visual_evidence.py) — 用实际附件工具和任务执行器验证相对位置、画面身份及最终交付。
  - **[auth/](unit/auth)**
    - [\_\_init\_\_.py](unit/auth/__init__.py) — 认证与身份访问单元测试包。
    - [test\_authorization\_catalog.py](unit/auth/test_authorization_catalog.py) — 验证配置授权目录稳定性、原子更新与权限映射闭合。
    - [test\_error\_registry.py](unit/auth/test_error_registry.py) — 用工作台自身的枚举、错误封套和状态码约束公开错误。
  - **[business\_workbench/](unit/business_workbench)**
    - [conftest.py](unit/business_workbench/conftest.py) — 工作台单元测试的授权会话。
    - [test\_accounts.py](unit/business_workbench/test_accounts.py) — 核对独立账户、会话截止、改密竞争与有界登录，不等待真实过期时间。
    - [test\_async\_ownership.py](unit/business_workbench/test_async_ownership.py) — 统一验证工作台真实异步操作的取消所有权；调用方取消不能提前释放底层资源。
    - [test\_citations.py](unit/business_workbench/test_citations.py) — 引用阅读投影保留原证据，验证结构化摘录及同文件不同构建的准确关联。
    - [test\_combined\_application.py](unit/business_workbench/test_combined_application.py) — 两个 HTTPS 面的路径和 Host 必须在进入各自认证中间件前隔离。
    - [test\_configuration\_context.py](unit/business_workbench/test_configuration_context.py) — 验证工作台身份进入共享会话后仍按原账户和认证来源重新核对。
    - [test\_diagnostic\_events.py](unit/business_workbench/test_diagnostic_events.py) — 实际格式化的工作台失败日志必须能通过独立维护校验，正文或语义混淆仍拒绝。
    - [test\_embedding\_device\_binding.py](unit/business_workbench/test_embedding_device_binding.py) — 验证嵌入服务只在所选设备上创建一次，同名容器与模型数据保持原状。
    - [test\_embedding\_installation.py](unit/business_workbench/test_embedding_installation.py) — 正式安装入口必须区分设备许可与访问外部服务的许可。
    - [test\_evaluation.py](unit/business_workbench/test_evaluation.py) — 评阅 HTTP 边界验证原正文、账户、内容身份、重复请求及失败响应。
    - [test\_evaluation\_definitions.py](unit/business_workbench/test_evaluation_definitions.py) — 评测标准 HTTP 行为：逐题修改、原身份重传、服务器确认账户与正文到期。
    - [test\_evaluation\_preparation.py](unit/business_workbench/test_evaluation_preparation.py) — 真实拟稿、增量合并与中断接续；只替代文件读取和持久端口，不模拟标准数据结构。
    - [test\_evaluation\_sources.py](unit/business_workbench/test_evaluation_sources.py) — 资料分析到拟稿的读取边界：真实目录校验、原文偏移及读取期间的访问变化。
    - [test\_host\_management.py](unit/business_workbench/test_host_management.py) — 验证宿主资源归属、演示容量恢复及安全事件转发，不运行真实 Docker 或删除宿主资源。
    - [test\_http\_responses.py](unit/business_workbench/test_http_responses.py) — 工作台 HTTP 路由的会话失效、就绪投影和故障响应。
    - [test\_https\_origin.py](unit/business_workbench/test_https_origin.py) — 工作台 HTTPS 来源、监听地址与请求授权。
    - [test\_import\_queue\_receipts.py](unit/business_workbench/test_import_queue_receipts.py) — 导入预览的可读回执与同批公共资料的访问修订。
    - [test\_knowledge\_installation.py](unit/business_workbench/test_knowledge_installation.py) — 验证新环境安装区分缺少资源和 Docker 读取故障，避免跳过错误或覆盖其他实例。
    - [test\_local\_permissions.py](unit/business_workbench/test_local_permissions.py) — 账户授权独立于插件的权限声明，工具目录只能按已有角色权限裁剪。
    - [test\_management\_intake.py](unit/business_workbench/test_management_intake.py) — 以窄来源和执行替身核对真实受理协调的失败窗口，不运行账户库或宿主程序。
    - [test\_mcp\_configuration\_errors.py](unit/business_workbench/test_mcp_configuration_errors.py) — 真实策略解析的字段问题经公开错误合同投影，不回显认证值、未知字段或异常上下文。
    - [test\_model\_catalog.py](unit/business_workbench/test_model_catalog.py) — 模型写入回执与只读部署目录的故障边界。
    - [test\_native\_maintenance\_boundary.py](unit/business_workbench/test_native_maintenance_boundary.py) — 验证原生工作台的真实进程互斥和日志内容边界，不启动或停止测试机上的服务。
    - [test\_oci\_diagnostic\_index.py](unit/business_workbench/test_oci_diagnostic_index.py) — 容器日志按实例采集。筛选、游标及不完整来源均使用工作台实际的查询入口。
    - [test\_ocr\_configuration\_http.py](unit/business_workbench/test_ocr_configuration_http.py) — OCR 管理 HTTP 使用同一策略服务；权限、字段归属和保存回执保持清晰。
    - [test\_ocr\_service.py](unit/business_workbench/test_ocr_service.py) — 真实 OCR 服务和插件验证授权、绑定与消费者生命周期；存储边界记录领取及结果采用。
    - [test\_operation\_runtime.py](unit/business_workbench/test_operation_runtime.py) — 工作台只消费知识控制接续计划，并维持账户能力与 helper 失败边界。
    - [test\_plugin\_management.py](unit/business_workbench/test_plugin_management.py) — 工作台管理只消费已绑定安装的配置与存储身份，不能借管理动作修改其他实例。
    - [test\_preview.py](unit/business_workbench/test_preview.py) — 验证建库前预览的真实 ACL、回收边界、读后复核及有界 CAS 读取。
    - [test\_runtime\_diagnostics.py](unit/business_workbench/test_runtime_diagnostics.py) — 验证诊断只读取项目日志、有界推进游标，并阻止原始正文进入安全事件与导出。
    - [test\_runtime\_entry\_paths.py](unit/business_workbench/test_runtime_entry_paths.py) — 本地业务工作台 Python 入口的物理路径归属测试。
    - [test\_runtime\_mounts.py](unit/business_workbench/test_runtime_mounts.py) — 任务恢复账本的运行路径必须绑定到可跨停服保留的受管目录。
    - [test\_session\_storage.py](unit/business_workbench/test_session_storage.py) — 工作台会话持久化与恢复校验使用登录时实际生成的凭据格式。
    - [test\_standalone\_server.py](unit/business_workbench/test_standalone_server.py) — 单机容器的安装绑定、运行凭据、地址漂移、HTTPS 启动与探针测试，不连接外部服务。
    - [test\_storage\_time.py](unit/business_workbench/test_storage_time.py) — 工作台对外float秒与PG整数UTC微秒之间采用明确的十进制半偶数舍入。
    - [test\_task\_rerun\_materials.py](unit/business_workbench/test_task_rerun_materials.py) — 验证“编辑后重新发送”仅从当前会话的原任务读取附件和资料范围。
    - [test\_upload\_accepted\_replay\_access.py](unit/business_workbench/test_upload_accepted_replay_access.py) — 上传提交与已受理重放均核对当前空间；端口替身覆盖 HTTP 决策，不模拟 PostgreSQL 受理。
    - [test\_upload\_preparation.py](unit/business_workbench/test_upload_preparation.py) — 验证上传交接调用的进程所有权与取消边界；自有子进程只执行受控测试载荷。
    - [test\_upload\_registration.py](unit/business_workbench/test_upload_registration.py) — 上传登记、原件清单与规则回执的字段和读取约束。
    - [test\_uploads.py](unit/business_workbench/test_uploads.py) — 上传文件格式识别及阻塞读写的取消、上下文和错误传播。
    - [test\_use\_conditions.py](unit/business_workbench/test_use_conditions.py) — 验证使用条件确认的 HTTP 身份边界和规范命令；事务行为另在真实 PostgreSQL 核对。
    - [test\_version\_commands.py](unit/business_workbench/test_version_commands.py) — 通过真实 HTTP 路由与规范解析器验证版本修订编码；不替代数据库的版本状态与授权检查。
  - **[composition/](unit/composition)**
    - [composition\_upstream\_test\_support.py](unit/composition/composition_upstream_test_support.py) — 可选模型组合根测试共享的注册表、配置、材料快照和实现替身。
    - [postgres\_support.py](unit/composition/postgres_support.py) — 组合根测试的显式 PostgreSQL Secret，保留正式加载和所有权校验。
    - [test\_agent\_configuration.py](unit/composition/test_agent_configuration.py) — 核对 agent 资源在 Settings、应用装配和隔离评测配置之间保持同一受理值。
    - [test\_application\_runtime\_plan.py](unit/composition/test_application_runtime_plan.py) — 正式 Settings 到无认证应用运行计划的等价投影测试。
    - [test\_composition\_runtime\_boundaries.py](unit/composition/test_composition_runtime_boundaries.py) — 组合根与运行治理关键失败分支回归测试。
    - [test\_critical\_material\_entry\_branches.py](unit/composition/test_critical_material_entry_branches.py) — 材料策略、严格 JSON 与 HTTP 组合入口的关键失败关闭分支测试。
    - [test\_knowledge\_runtime.py](unit/composition/test_knowledge_runtime.py) — 活动来源端口的运行期装配与知识读取资源共享，不依赖数据库或安装环境。
    - [test\_material\_runtime\_boundaries.py](unit/composition/test_material_runtime_boundaries.py) — 材料门禁关键切片的负向、边界与失败关闭测试。
    - [test\_runtime\_app\_lifecycle.py](unit/composition/test_runtime_app_lifecycle.py) — 正式 Uvicorn factory 与 lifespan 懒装配边界的回归测试。
    - [test\_shared\_model\_admission.py](unit/composition/test_shared_model_admission.py) — 验证相同服务的聊天和视觉不会各占一份容量。
    - [test\_upstream\_composition\_readiness.py](unit/composition/test_upstream_composition_readiness.py) — 可选上游 readiness 命名闭集、非 HTTP 探测规格和失败后完整关闭测试。
    - [test\_upstream\_model.py](unit/composition/test_upstream_model.py) — 日常模型 Settings 投影闭包、DTO 漂移拒绝和 readiness 身份测试。
    - [test\_upstream\_profiles.py](unit/composition/test_upstream_profiles.py) — 可选上游按运行开关和材料准入编译唯一实现计划、延迟创建资源的测试。
  - **[conversation/](unit/conversation)**
    - [conftest.py](unit/conversation/conftest.py) — 会话持久化测试的 PostgreSQL 准备范围。
    - [conversation\_api\_test\_support.py](unit/conversation/conversation_api_test_support.py) — 会话 HTTP、应用用例与内存/PostgreSQL 存储测试共享的客户端、替身和断言。
    - [test\_api\_answers.py](unit/conversation/test_api_answers.py) — 真实任务答案的唯一持久归属及公开内容安全边界。
    - [test\_api\_authorization.py](unit/conversation/test_api_authorization.py) — 在真实的工作台和 PostgreSQL 上校验会话、附件和消息授权。
    - [test\_api\_history.py](unit/conversation/test_api_history.py) — PostgreSQL 会话历史的稳定分页、可读摘要、短窗恢复和公开文本过滤测试。
    - [test\_api\_idempotency.py](unit/conversation/test_api_idempotency.py) — 消息幂等的主体隔离、重放、租约接管和失败重试测试。
    - [test\_api\_protocol.py](unit/conversation/test_api_protocol.py) — 会话执行续权与幂等重放、消息限流及危险输出持久化边界测试。
    - [test\_api\_runtime.py](unit/conversation/test_api_runtime.py) — 会话缺失对象和有界 Store 调用的运行边界测试。
    - [test\_api\_storage.py](unit/conversation/test_api_storage.py) — 当前会话 PostgreSQL 的授权空间、Scope 上限、严格结构、软删除与事实恢复测试。
    - [test\_api\_tools.py](unit/conversation/test_api_tools.py) — 同一会话入口把业务目标交给任务循环，工具观察与补答均由原生模型轮次承接。
    - [test\_business\_audit\_contracts.py](unit/conversation/test_business_audit_contracts.py) — 业务审计纯模型、请求范围裁决与响应前写入配置的不变量测试。
    - [test\_capabilities.py](unit/conversation/test_capabilities.py) — 基座与动态业务插件能力目录：状态、当前权限、脱敏输出和公开 HTTP 合同。
    - [test\_context\_security.py](unit/conversation/test_context_security.py) — 验证工作台输入与服务端可信权限范围。
    - [test\_conversation\_component\_boundaries.py](unit/conversation/test_conversation_component_boundaries.py) — 会话用例、内存存储与 PostgreSQL 职责组件的边界测试。
    - [test\_conversation\_schema.py](unit/conversation/test_conversation_schema.py) — 会话消息与展示 Schema 的字段、类型和公开内容校验测试。
    - [test\_governance\_security\_decisions.py](unit/conversation/test_governance_security_decisions.py) — 幂等、请求配额与安全出站的规范决策测试。
    - [test\_idempotency\_execution\_lease.py](unit/conversation/test_idempotency_execution_lease.py) — 消息幂等执行租约在内存与 Postgres Store 全部写路径上的共同边界测试。
    - [test\_knowledge\_external\_inventory.py](unit/conversation/test_knowledge_external_inventory.py) — 外部观察绑定原运行实例；停止进程、过期观察和未知卷文件不能形成在线清退证明。
    - [test\_knowledge\_scope.py](unit/conversation/test_knowledge_scope.py) — 验证会话创建准入及消息、独立任务的资料范围，不依赖 PostgreSQL 或模型。
    - [test\_long\_conversation\_recall.py](unit/conversation/test_long_conversation_recall.py) — 核对长会话中的原话回读、授权范围、模型输入和最终答复。
    - [test\_material\_integration.py](unit/conversation/test_material_integration.py) — 真实集成材料门禁单元测试。
    - [test\_message\_execution.py](unit/conversation/test_message_execution.py) — 消息执行协调器的顺序、心跳、截止时间和治理键测试。
    - [test\_operation\_conversation\_admission.py](unit/conversation/test_operation_conversation_admission.py) — 内部作业真实会话与受理审计的 PostgreSQL 原子合同。
    - [test\_operation\_message\_execution.py](unit/conversation/test_operation_message_execution.py) — 消息公共用例接受显式操作上下文；PostgreSQL 恢复真实执行，不构造 TrustedContext 或 token。
    - [test\_public\_text\_validation.py](unit/conversation/test_public_text_validation.py) — 公开文本、安全引用和模型输出泄露形态校验测试。
    - [test\_response\_envelope.py](unit/conversation/test_response_envelope.py) — 统一响应体单元测试。
    - [test\_task\_message\_boundary.py](unit/conversation/test_task_message_boundary.py) — 会话只关联任务，不能借退役原文位置协议发布另一份资料正文。
    - [test\_titles.py](unit/conversation/test_titles.py) — 首问占位在截断边界保持有效短文本。
  - **[deployment/](unit/deployment)**
    - **[artifacts/](unit/deployment/artifacts)**
      - [\_candidate\_wheel\_test\_support.py](unit/deployment/artifacts/_candidate_wheel_test_support.py) — 安装制品行为测试共用的合法 wheel 与既有 manifest 夹具，不模拟宿主发布。
      - [asset\_test\_support.py](unit/deployment/artifacts/asset_test_support.py) — 资产与标准包测试共用的静态原件、索引和内存 Registry，不连接外部服务。
      - [test\_asset\_distribution.py](unit/deployment/artifacts/test_asset_distribution.py) — 验证离线制品的来源绑定、索引、成员传输和发布核验。
      - [test\_candidate\_wheel.py](unit/deployment/artifacts/test_candidate_wheel.py) — 选定 wheel 的输入完整性与隔离安装进程行为。
      - [test\_clamav\_signature\_source.py](unit/deployment/artifacts/test_clamav_signature_source.py) — 验证 ClamAV 固定特征源只有一条稳定观察路径。
      - [test\_clamav\_signature\_source\_name\_binding.py](unit/deployment/artifacts/test_clamav_signature_source_name_binding.py) — 通过真实目录换绑验证 ClamAV 快照始终对应固定来源路径而非已移走的旧目录。
      - [test\_container\_image\_identity.py](unit/deployment/artifacts/test_container_image_identity.py) — 验证共享 OCI 与本机 Docker 镜像身份的纯只读闭环。
      - [test\_frontend\_artifact.py](unit/deployment/artifacts/test_frontend_artifact.py) — 验证 Vite 清单与实际静态文件闭包使用同一规范身份。
      - [test\_import\_image\_build\_context.py](unit/deployment/artifacts/test_import_image_build_context.py) — 资料处理镜像构建上下文只消费冻结候选中真实存在的 owner。
      - [test\_import\_image\_build\_verification\_records.py](unit/deployment/artifacts/test_import_image_build_verification_records.py) — 两个 binding 镜像从真实冻结 owner 形成精确构建验证记录。
      - [test\_install\_operator\_account.py](unit/deployment/artifacts/test_install_operator_account.py) — 首次安装的操作者账号由知识任务和工作台共用同一身份合同。
      - [test\_install\_task\_asset\_preflight.py](unit/deployment/artifacts/test_install_task_asset_preflight.py) — 安装任务在更改实例和服务前拒绝损坏的离线制品。
      - [test\_native\_asset\_tools.py](unit/deployment/artifacts/test_native_asset_tools.py) — 核验选定原生工具的解包、入口与子进程环境。
      - [test\_package\_asset\_cli.py](unit/deployment/artifacts/test_package_asset_cli.py) — 标准包资产命令的真实入口、离线续作与缺件传输；不执行合成工具或访问远端。
      - [test\_package\_distribution.py](unit/deployment/artifacts/test_package_distribution.py) — 标准包与固定产品索引的离线接缝；不依赖原 Git 检出、构建 context 或远端服务。
      - [test\_package\_inputs.py](unit/deployment/artifacts/test_package_inputs.py) — 标准包冻结需求、轻量查询与实际资源核验的接缝。
      - [test\_package\_publication\_sources.py](unit/deployment/artifacts/test_package_publication_sources.py) — 以真实小型 Git 检出、原锁归档和标准包验证来源；不执行合成工具或发布远端内容。
      - [test\_postgres\_init\_once.py](unit/deployment/artifacts/test_postgres_init_once.py) — 验证 PostgreSQL init-once 的空目录、离线 bootstrap 与秘密销毁边界。
      - [test\_prepare\_assets.py](unit/deployment/artifacts/test_prepare_assets.py) — 验证离线资产复用、缺件补齐与输入身份拒绝，不连接网络或启动服务。
      - [test\_product\_publication.py](unit/deployment/artifacts/test_product_publication.py) — 使用有状态 API 替身验证产品发行闭合与失败恢复，不连接 GitHub 或 Registry。
      - [test\_project\_image\_assets.py](unit/deployment/artifacts/test_project_image_assets.py) — 核对项目镜像的源码身份、构建上下文、OCI 层和发布标签。
      - [test\_project\_runtime\_tools.py](unit/deployment/artifacts/test_project_runtime_tools.py) — 离线工具必须由完整 OCI 链证明，缺件和损坏不能触发联网替换。
      - [test\_source\_asset\_cli.py](unit/deployment/artifacts/test_source_asset_cli.py) — 源码资产命令的用途选择、缓存身份、离线准备与指定程序执行。
      - [test\_system\_package\_inputs.py](unit/deployment/artifacts/test_system_package_inputs.py) — 系统包构建输入必须完整验真；损坏、额外成员或锁外路径不能进入安装阶段。
      - [test\_workbench\_compose\_images.py](unit/deployment/artifacts/test_workbench_compose_images.py) — 单机容器构建输入、双目标和离线边界。
      - [test\_workbench\_ports.py](unit/deployment/artifacts/test_workbench_ports.py) — 工作台端口隔离和构建入口的约束。
      - [test\_workbench\_release.py](unit/deployment/artifacts/test_workbench_release.py) — 公开单机发行的仓库摘要、可重复核对、附件及权限边界。
    - [\_\_init\_\_.py](unit/deployment/__init__.py) — 部署控制面单元测试。
    - [\_instance\_test\_support.py](unit/deployment/_instance_test_support.py) — 安装和宿主边界测试共用显式工作台登记，避免以目录猜测端点。
    - [conftest.py](unit/deployment/conftest.py) — 部署测试使用的临时节点身份。
    - [package\_test\_support.py](unit/deployment/package_test_support.py) — 标准包与镜像归档测试共用的微型字节构造，不运行工具或容器。
    - [plugin\_catalog\_test\_support.py](unit/deployment/plugin_catalog_test_support.py) — 工具目录测试使用合成工单工具合同和异构专项工具，目录不由部署自检或固定枚举推导。
    - [self\_check\_support.py](unit/deployment/self_check_support.py) — 控制面纯合同测试的不可变自检收据样本，不宣称数据库实际自检通过。
    - [standalone\_support.py](unit/deployment/standalone_support.py) — 单机安装与维护测试共享的隔离卷和首装事务替身。
    - [support.py](unit/deployment/support.py) — 集中提供部署控制测试共享的稳定构造器与无 shell 命令替身。
    - [test\_application\_postgres.py](unit/deployment/test_application_postgres.py) — 应用 PG 部署合同：角色隔离、供给链闭包和生产/候选资源不得互相代替。
    - [test\_bounded\_subprocess.py](unit/deployment/test_bounded_subprocess.py) — 验证部署外部进程边界在异常输出和超时下仍保持有界。
    - [test\_buildkit\_registry\_config.py](unit/deployment/test_buildkit_registry_config.py) — 验证 Docker Engine mirror 到项目 BuildKit 配置的安全投影。
    - [test\_buildkit\_transport.py](unit/deployment/test_buildkit_transport.py) — 验证宿主默认出口、BuildKit 链路与 TCPMSS 的归属及可逆状态。
    - [test\_buildx\_identity.py](unit/deployment/test_buildx_identity.py) — 验证 Buildx 登记到唯一 BuildKit 容器的身份闭合边界。
    - [test\_candidate\_postgres\_cleanup.py](unit/deployment/test_candidate_postgres_cleanup.py) — 候选 PostgreSQL 退役的精确范围、写前冻结与中断恢复回归。
    - [test\_cli\_presentation.py](unit/deployment/test_cli_presentation.py) — 验证 CLI 结果合同、Human Presenter 与标准通道边界。
    - [test\_configuration\_rollout.py](unit/deployment/test_configuration_rollout.py) — 核对模型窗口的受影响用途、真实内核许可、失败恢复与原生文件权限。
    - [test\_deployment\_cli\_routes.py](unit/deployment/test_deployment_cli_routes.py) — 验证人工嵌套路由与稳定 flat JSON 机器接口共享同一命令登记。
    - [test\_deployment\_contract\_closure.py](unit/deployment/test_deployment_contract_closure.py) — 验证部署输入、Secret/TLS、镜像与 release 输入唯一目录的闭合失败。
    - [test\_deployment\_control\_plane.py](unit/deployment/test_deployment_control_plane.py) — 验证 Profile、plan、命令/阶段注册表和统一 Python 运行时边界。
    - [test\_deployment\_control\_plane\_boundaries.py](unit/deployment/test_deployment_control_plane_boundaries.py) — 验证部署计划、候选与晋级阶段、宿主文件和历史清理行为。
    - [test\_deployment\_export.py](unit/deployment/test_deployment_export.py) — 部署清单只读登记事实，凭据、运行观察与文件交付各自保持明确边界。
    - [test\_deployment\_network\_evidence.py](unit/deployment/test_deployment_network_evidence.py) — 验证部署网络发现、Compose 网络配置、容器挂接与切换前后的网络身份。
    - [test\_deployment\_operational\_safety.py](unit/deployment/test_deployment_operational_safety.py) — 验证发布事务复用运维脱敏真源。
    - [test\_deployment\_path\_dependencies.py](unit/deployment/test_deployment_path_dependencies.py) — 部署宿主依赖投影只展示合同声明的路径，不读取文件或暴露配置正文。
    - [test\_deployment\_release\_readiness.py](unit/deployment/test_deployment_release_readiness.py) — 验证候选准备、readiness、显式晋升边界与恢复编排。
    - [test\_deployment\_self\_check.py](unit/deployment/test_deployment_self_check.py) — 验证候选镜像内自检的结构语义、Docker 沙箱与可恢复清理。
    - [test\_edge\_probe\_control.py](unit/deployment/test_edge_probe_control.py) — 验证正式 TLS 边缘探针的受限容器命令与结果闭包。
    - [test\_edge\_public\_identity.py](unit/deployment/test_edge_public_identity.py) — 验证 TLS 公共身份文档与生产宿主文件边界。
    - [test\_evidence\_control.py](unit/deployment/test_evidence_control.py) — 统一证据合同、来源安全投影和 CLI 路由的定向测试。
    - [test\_instance\_configuration.py](unit/deployment/test_instance_configuration.py) — 用当前实例声明核对工作台、模型配置与推理节点的权限边界。
    - [test\_instance\_isolation.py](unit/deployment/test_instance_isolation.py) — 实例根、冻结材料、命令归属和跨实例重定向的行为验证。
    - [test\_knowledge\_application\_binding.py](unit/deployment/test_knowledge_application_binding.py) — 正式发布登记真实应用根，维护消费同一记录；换主、配置漂移和 inverse 保持闭合。
    - [test\_knowledge\_instance\_resources.py](unit/deployment/test_knowledge_instance_resources.py) — 实例登记同时隔离执行、网络和权限；查询保留逻辑角色并绑定实际资源。
    - [test\_knowledge\_network\_preflight.py](unit/deployment/test_knowledge_network_preflight.py) — 知识安装前拒绝跨实例网络与宿主路由冲突，不创建或修改宿主资源。
    - [test\_knowledge\_query\_binding.py](unit/deployment/test_knowledge_query_binding.py) — 验证知识查询绑定的冻结、来源身份及宿主运行材料核验。
    - [test\_managed\_sudo.py](unit/deployment/test_managed_sudo.py) — 完整 sudo 授权必须对应受管入口，保留否定顺序且区分相关和无关 Defaults。
    - [test\_model\_management.py](unit/deployment/test_model_management.py) — 验证模型管理命令的输入校验、宿主传输与实例回执。
    - [test\_network\_show.py](unit/deployment/test_network_show.py) — 网络查询证明配置与来源，不把文件、容器或插件状态冒充连通性。
    - [test\_node\_services.py](unit/deployment/test_node_services.py) — 实例角色必须归属唯一节点，实例卸载始终保留共享服务。
    - [test\_node\_transport.py](unit/deployment/test_node_transport.py) — 公开 Compose 入口的安装顺序、冻结材料和撤销沿真实节点调用链验证。
    - [test\_ocr\_worker.py](unit/deployment/test_ocr_worker.py) — 真实自有子进程验证取消回收；不启动 CUDA，也不把 GPU 评测塞入单元测试。
    - [test\_operator\_control.py](unit/deployment/test_operator_control.py) — 验证运维 CLI、日志 v3 投影与显示、登记对象、备份 catalog 和支持包边界。
    - [test\_package\_archive.py](unit/deployment/test_package_archive.py) — 验证标准包压缩原件、静态描述与精确载荷的单遍闭合，不调用容器或网络。
    - [test\_plugin\_configuration\_files.py](unit/deployment/test_plugin_configuration_files.py) — 插件配置的宿主元数据预检只接受可独立原子轮换的普通私密文件。
    - [test\_postgres\_secret\_publication.py](unit/deployment/test_postgres_secret_publication.py) — 验证 PostgreSQL 凭据及治理密钥的发布权限、职责绑定与正式部署消费边界。
    - [test\_prebuilt\_deployment.py](unit/deployment/test_prebuilt_deployment.py) — 预制包进入既有快照和镜像阶段的行为验证；微型原件不代表可运行服务。
    - [test\_project\_buildx.py](unit/deployment/test_project_buildx.py) — 验证项目 Buildx 原件、独立客户端和禁止回退或自动修补的执行边界。
    - [test\_protected\_instances.py](unit/deployment/test_protected_instances.py) — 验证同机保护声明的严格语义、双向目录隔离与冻结摘要，不接触真实部署资源。
    - [test\_runtime\_image\_build\_api.py](unit/deployment/test_runtime_image_build_api.py) — 验证部署角色镜像的构建输入、身份、启动模块和验收记录。
    - [test\_runtime\_module\_authorization.py](unit/deployment/test_runtime_module_authorization.py) — 验证当前运行模块的静态闭包、入口授权与角色隔离。
    - [test\_standalone\_database.py](unit/deployment/test_standalone_database.py) — 单机容器角色分配、TLS 绑定、已有实例重试及管理员保护的离线用例。
    - [test\_standalone\_maintenance.py](unit/deployment/test_standalone_maintenance.py) — 单机停机维护的端口切换、证书续签与断点恢复。复用首装测试的实例卷与真实回执。
    - [test\_standalone\_model.py](unit/deployment/test_standalone_model.py) — 单机容器的模型授权、私密投影与首次登记，测试不连接真实服务或数据库。
    - [test\_standalone\_recovery.py](unit/deployment/test_standalone_recovery.py) — 单机停机备份与空卷迁移。离线验证真实加密归档、证书、角色投影及两类治理账本。
    - [test\_standalone\_setup.py](unit/deployment/test_standalone_setup.py) — 单机容器安装向导的输入、实例归属、首管创建与中断恢复，不启动 Docker 或数据库。
    - [test\_standard\_package.py](unit/deployment/test_standard_package.py) — 标准包身份、纯输入边界与安装路径投影的行为验证。
    - [test\_workbench\_journal.py](unit/deployment/test_workbench_journal.py) — 工作台 journal 的目标选择、事件来源和脱敏行为。
    - [test\_workbench\_package.py](unit/deployment/test_workbench_package.py) — 核对单机包的可选模型、网络授权、显式空配置与离线入门材料。
  - **[docs/](unit/docs)**
    - [test\_database\_reference.py](unit/docs/test_database_reference.py) — 核对知识库表定义摘录的语句边界，样本只写入测试临时目录。
    - [test\_document\_links.py](unit/docs/test_document_links.py) — 验证 Markdown 本地路径、锚点、编码和跳过规则。
    - [test\_readme\_lifecycle.py](unit/docs/test_readme_lifecycle.py) — README 生命周期声明的首行约束和代码示例边界。
    - [test\_repository\_responsibilities.py](unit/docs/test_repository_responsibilities.py) — README 职责导航 v2 的物理分区、渲染、同步与 CLI 契约测试。
    - [test\_repository\_responsibility\_generated\_regions.py](unit/docs/test_repository_responsibility_generated_regions.py) — README 职责导航生成区的解析、同步与敏感内容检查测试。
    - [test\_repository\_responsibility\_sources.py](unit/docs/test_repository_responsibility_sources.py) — 验证仓库职责 provider 的唯一选择、机器登记和摘要安全边界。
    - [test\_responsibility\_text.py](unit/docs/test_responsibility_text.py) — 验证职责文本解析器对真实说明、前置指令和无效输入的失败关闭边界。
  - **[filesystem/](unit/filesystem)**
    - [test\_approved\_isolated\_root.py](unit/filesystem/test_approved_isolated_root.py) — 隔离批准根只扩展显式持有句柄的访问，保留生产权限和真实路径绑定边界。
    - [test\_directory\_lock.py](unit/filesystem/test_directory_lock.py) — 验证 Linux 目录锁的共享读、排他写和异常释放。
    - [test\_durability.py](unit/filesystem/test_durability.py) — 目录项耐久化原语的平台与描述符生命周期测试。
    - [test\_posix\_file\_identity.py](unit/filesystem/test_posix_file_identity.py) — 验证共用 POSIX 读取器的非阻塞准入、精确身份和失败后描述符释放。
    - [test\_runtime\_source\_verifier.py](unit/filesystem/test_runtime_source_verifier.py) — 镜像 runtime 源码与正式 distribution 只读验证器的行为测试。
  - **[host\_runtime/](unit/host_runtime)**
    - **[knowledge\_base/](unit/host_runtime/knowledge_base)**
      - **[build/](unit/host_runtime/knowledge_base/build)**
        - [test\_build\_finalization\_tokenizer.py](unit/host_runtime/knowledge_base/build/test_build_finalization_tokenizer.py) — 核对控制收尾分词器的完整调用绑定、固定只读挂载和同调用文件清理。
        - [test\_build\_runtime\_binding.py](unit/host_runtime/knowledge_base/build/test_build_runtime_binding.py) — 生产构建运行器必须与 broker 密封的任务权限保持同一身份。
        - [test\_build\_wake.py](unit/host_runtime/knowledge_base/build/test_build_wake.py) — 持久构建唤醒的代次、轮转与规范编码行为。
      - **[execution/](unit/host_runtime/knowledge_base/execution)**
        - [\_deployment\_paths\_test\_support.py](unit/host_runtime/knowledge_base/execution/_deployment_paths_test_support.py) — 共享隔离部署路径 fixture 及其清理生命周期。
        - [\_linux\_launcher\_security\_test\_support.py](unit/host_runtime/knowledge_base/execution/_linux_launcher_security_test_support.py) — 共享 Linux 启动器安全用例的执行配置构造器。
        - [\_linux\_task\_engine\_profile\_resolution\_test\_support.py](unit/host_runtime/knowledge_base/execution/_linux_task_engine_profile_resolution_test_support.py) — 共享 Linux 任务配置、恢复输入与临时挂载 fixture。
        - [test\_content\_task\_broker\_client.py](unit/host_runtime/knowledge_base/execution/test_content_task_broker_client.py) — 验证父资料处理容器的 SOCK\_SEQPACKET broker 客户端与 FD 所有权。
        - [test\_content\_task\_broker\_host.py](unit/host_runtime/knowledge_base/execution/test_content_task_broker_host.py) — 生产内容子任务宿主适配器的固定身份与生命周期聚焦测试。
        - [test\_content\_task\_broker\_process.py](unit/host_runtime/knowledge_base/execution/test_content_task_broker_process.py) — 验证 content-task broker 的 FD5 锁交接与 operation 根崩溃恢复。
        - [test\_content\_task\_broker\_worker.py](unit/host_runtime/knowledge_base/execution/test_content_task_broker_worker.py) — 验证宿主内容任务 broker 的冻结消息、身份与清理状态机。
        - [test\_deployment\_paths.py](unit/host_runtime/knowledge_base/execution/test_deployment_paths.py) — 部署路径保持生产默认值，并将隔离文件与已有输入摘要绑定到同一运行。
        - [test\_launcher\_host\_observation.py](unit/host_runtime/knowledge_base/execution/test_launcher_host_observation.py) — 核对实际 loaded 执行数组、socket ACL 和有界宿主查询的行为。
        - [test\_linux\_launcher\_entry.py](unit/host_runtime/knowledge_base/execution/test_linux_launcher_entry.py) — 验证宿主 launcher 因候选锁不合格而拒绝启动、绑定记录时效与自包含制品。
        - [test\_linux\_launcher\_security.py](unit/host_runtime/knowledge_base/execution/test_linux_launcher_security.py) — 验证 Linux launcher 的短时上下文与 systemd 最小提权边界。
        - [test\_linux\_local\_launcher.py](unit/host_runtime/knowledge_base/execution/test_linux_local_launcher.py) — 验证 Linux root 启动器的 UID 分流、上下文换绑和精确清理。
        - [test\_linux\_task\_engine\_profile\_resolution.py](unit/host_runtime/knowledge_base/execution/test_linux_task_engine_profile_resolution.py) — 验证 Docker one-shot 引擎每次入口只解析一次冻结 profile。
        - [test\_one\_shot\_runner.py](unit/host_runtime/knowledge_base/execution/test_one_shot_runner.py) — 运行真实 shell 分发，验证已登记的诊断入口与额外参数边界。
        - [test\_one\_shot\_task\_input\_cache.py](unit/host_runtime/knowledge_base/execution/test_one_shot_task_input_cache.py) — 验证不可变一次性任务输入只在构造时规范化，解析仍独立拒绝篡改。
        - [test\_operation\_authority\_relay.py](unit/host_runtime/knowledge_base/execution/test_operation_authority_relay.py) — 真实 Unix 帧和空网络空间核对授权中继；受限端只能请求当前操作的权限裁决。
        - [test\_task\_result\_files.py](unit/host_runtime/knowledge_base/execution/test_task_result_files.py) — 验证专用结果目录、记录的原子发布和异常文件保留。
        - [test\_task\_runtime\_files.py](unit/host_runtime/knowledge_base/execution/test_task_runtime_files.py) — 原子恢复文件发布的完整可见性、父目录绑定和锁交接。
      - **[governance/](unit/host_runtime/knowledge_base/governance)**
        - [\_application\_deletion\_result\_test\_support.py](unit/host_runtime/knowledge_base/governance/_application_deletion_result_test_support.py) — 共享应用删除任务与回读结果构造器。
        - [\_application\_lifecycle\_test\_support.py](unit/host_runtime/knowledge_base/governance/_application_lifecycle_test_support.py) — 共享应用运行绑定与容器观测构造器。
        - [\_application\_maintenance\_window\_test\_support.py](unit/host_runtime/knowledge_base/governance/_application_maintenance_window_test_support.py) — 共享应用维护窗口的一次性工作器输入。
        - [\_application\_runtime\_binding\_test\_support.py](unit/host_runtime/knowledge_base/governance/_application_runtime_binding_test_support.py) — 共享应用安装记录与宿主存储布局构造器。
        - [\_binding\_probe\_test\_support.py](unit/host_runtime/knowledge_base/governance/_binding_probe_test_support.py) — 共享候选探针请求、宿主观测与构建身份替身。
        - [test\_application\_deletion\_result.py](unit/host_runtime/knowledge_base/governance/test_application_deletion_result.py) — 任务擦除与应用、知识控制面的独立证明；保持原来源、时间和义务身份。
        - [test\_application\_interruption\_host.py](unit/host_runtime/knowledge_base/governance/test_application_interruption_host.py) — 原维护失败的实际 Docker 观察边界；不停止真实服务、不伪造物理清退成功。
        - [test\_application\_lifecycle.py](unit/host_runtime/knowledge_base/governance/test_application_lifecycle.py) — 宿主维护前真实 Docker 读边界的绑定拒绝，不使用真实业务服务或停止动作。
        - [test\_application\_log\_inventory.py](unit/host_runtime/knowledge_base/governance/test_application_log_inventory.py) — 验证运行中容器的完整日志清单；正文、重复键和截断不能被元数据投影掩盖。
        - [test\_application\_maintenance\_lock.py](unit/host_runtime/knowledge_base/governance/test_application_maintenance_lock.py) — 验证应用维护跨调用实际目录 flock、原未知 owner 和已登记对账身份的互斥。
        - [test\_application\_maintenance\_window.py](unit/host_runtime/knowledge_base/governance/test_application_maintenance_window.py) — 应用维护的原双截止由宿主和容器共用，新的执行阶段不会续开五分钟窗口。
        - [test\_application\_runtime\_binding.py](unit/host_runtime/knowledge_base/governance/test_application_runtime_binding.py) — 应用维护只能消费本次安装记录和原代次，真实 FD 拒绝替换、链接及异常退出换绑。
        - [test\_application\_terminal\_recovery.py](unit/host_runtime/knowledge_base/governance/test_application_terminal_recovery.py) — SQL 已采用但清理前崩溃，或原容器删除后清理响应未知，均只读原终态重发原清理。
        - [test\_binding\_probe.py](unit/host_runtime/knowledge_base/governance/test_binding_probe.py) — 验证固定 binding provider 的输入字段、结果/验证记录同源和安装制品身份。
        - [test\_native\_application\_control.py](unit/host_runtime/knowledge_base/governance/test_native_application_control.py) — 原生维护只消费固定观察与清理能力，并绑定原安装与运行身份。
      - **[query/](unit/host_runtime/knowledge_base/query)**
        - [test\_query\_model\_installation.py](unit/host_runtime/knowledge_base/query/test_query_model_installation.py) — Linux 模型投影以指定应用身份读取模型凭据，核验安装配置。
      - [conftest.py](unit/host_runtime/knowledge_base/conftest.py) — 宿主安装测试共用的候选 wheel 快照及其实际 launcher 制品。
    - [test\_operation\_entry.py](unit/host_runtime/test_operation_entry.py) — 宿主操作与资料准备入口只执行固定动作，不接受自由命令或路径。
    - [test\_operation\_observation.py](unit/host_runtime/test_operation_observation.py) — 固定后台单元只读取实际执行身份与安全诊断，不裁决业务接续。
  - **[knowledge\_base/](unit/knowledge_base/README.md)** — 知识库能力与合同测试
  - **[lyraflock\_server/](unit/lyraflock_server)**
    - [installation\_support.py](unit/lyraflock_server/installation_support.py) — 仅测试使用的完整候选安装清单；每个根、端口和职责都显式给出。
    - [test\_account\_command\_boundary.py](unit/lyraflock_server/test_account_command_boundary.py) — 本机账户命令不依赖Web与聊天文件；身份恢复仍使用真实PG账号事务。
    - [test\_admin\_readiness.py](unit/lyraflock_server/test_admin_readiness.py) — 受管启动前核验现有PG账号；失败和成功都不安装表或修改身份数据。
    - [test\_application\_instance\_resources.py](unit/lyraflock_server/test_application_instance_resources.py) — 实例配置必须足以推导所有宿主入口，缺失或混用均拒绝。
    - [test\_bootstrap\_admin.py](unit/lyraflock_server/test_bootstrap_admin.py) — 真实 PostgreSQL 首次管理员随机凭据的待交付、重试及防覆盖状态。
    - [test\_caddy\_identity.py](unit/lyraflock_server/test_caddy_identity.py) — 正式入口校验锁定版本 Caddy 的 Go 元数据和可执行路径。
    - [test\_capacity\_sampling\_installation.py](unit/lyraflock_server/test_capacity_sampling_installation.py) — 容量采样安装只使用实例登记的资源，首采失败不会启用无效定时器。
    - [test\_data\_root\_installation.py](unit/lyraflock_server/test_data_root_installation.py) — 工作台首装只修复专用数据父目录的遍历权和知识维护目录身份。
    - [test\_database\_channel.py](unit/lyraflock_server/test_database_channel.py) — 数据库代理固定使用宿主回环与登记端点，移除动作不接管无归属文件。
    - [test\_evaluation\_authority.py](unit/lyraflock_server/test_evaluation_authority.py) — 评测和校准沿知识库已登记的发布父关系绑定原操作者，不接受客户端模拟身份。
    - [test\_evaluation\_control.py](unit/lyraflock_server/test_evaluation_control.py) — 校准控制入口读取真实候选配置，有限小数不受业务报文整数限制影响。
    - [test\_evaluation\_deployment.py](unit/lyraflock_server/test_evaluation_deployment.py) — 部署编排复用真实校准协议与候选预算；替换宿主执行，不将单测当成实机校准证据。
    - [test\_formal\_environment.py](unit/lyraflock_server/test_formal_environment.py) — 受管 EnvironmentFile 只能包含正式 Settings 可解释的当前输入。
    - [test\_host\_model\_configuration.py](unit/lyraflock_server/test_host_model_configuration.py) — 原生模型管理只由应用身份读取凭据，保留成功和失败的管理回执。
    - [test\_import\_preparation.py](unit/lyraflock_server/test_import_preparation.py) — 验证 root 导入交接的文件所有权、规范包复制和重放；所有副作用仅位于测试目录。
    - [test\_import\_publication.py](unit/lyraflock_server/test_import_publication.py) — 验证不可变导入包的实际发布竞争、获胜身份核验、失败保留与清理；复用同一真实包 fixture。
    - [test\_install\_source\_layout.py](unit/lyraflock_server/test_install_source_layout.py) — 安装源码布局随声明迁移，非 wheel 导入根不遮蔽选定的正式 wheel。
    - [test\_installation\_path\_boundaries.py](unit/lyraflock_server/test_installation_path_boundaries.py) — 安装路径必须只有一种文件系统解释，三个不同权限域的根不得互相包含。
    - [test\_knowledge\_binding.py](unit/lyraflock_server/test_knowledge_binding.py) — 同版知识接入必须保留原主体、存储与引用，预览不落盘，失败不覆盖原入口。
    - [test\_managed\_postgres\_resources.py](unit/lyraflock_server/test_managed_postgres_resources.py) — 验证宿主管理与候选引导只使用显式绑定的工作台资源。
    - [test\_operation\_authority.py](unit/lyraflock_server/test_operation_authority.py) — 真实 PG 宿主按原主体裁决；空网络 broker 只能经私有中继取得当前权限交集。
    - [test\_postgres\_installation\_secrets.py](unit/lyraflock_server/test_postgres_installation_secrets.py) — Linux 安装预检核独立职责 Secret 的真实文件权限、实例绑定和端点闭集。
    - [test\_publication\_maintenance.py](unit/lyraflock_server/test_publication_maintenance.py) — 发布维护的暂时失败、唤醒限频与权限丢失保持可恢复且不伪造业务终态。
    - [test\_query\_mount\_installation.py](unit/lyraflock_server/test_query_mount_installation.py) — 查询挂载只接受知识安装器列出的必需资源，并核对其真实路径。
    - [test\_tls\_certificate.py](unit/lyraflock_server/test_tls_certificate.py) — 安装前核实证书覆盖工作台地址，检查有效期及私钥匹配关系。
    - [test\_visual\_backfill.py](unit/lyraflock_server/test_visual_backfill.py) — 验证补建从操作员受理、回读回执到宿主处理的身份边界。
  - **[model\_gateway/](unit/model_gateway)**
    - [model\_gateway\_test\_support.py](unit/model_gateway/model_gateway_test_support.py) — 模型 Gateway、provider 注册/计划、材料门禁与协议测试共享的请求、实现替身和断言。
    - [test\_gateway\_contracts.py](unit/model_gateway/test_gateway_contracts.py) — 模型 Gateway 与 provider 注册表的能力、材料、调用形状、错误脱敏和公开输出合同测试。
    - [test\_model\_provider\_runtime\_boundaries.py](unit/model_gateway/test_model_provider_runtime_boundaries.py) — 模型 provider 通用注册表的负向分支与生命周期状态机测试。
    - [test\_native\_tools.py](unit/model_gateway/test_native_tools.py) — Ollama 原生工具轮次、续接私密字段和输入身份协议测试。
    - [test\_ollama\_protocol.py](unit/model_gateway/test_ollama_protocol.py) — Ollama 目标规范化、readiness、原生请求/响应映射和模型输出安全边界测试。
    - [test\_ollama\_stream.py](unit/model_gateway/test_ollama_stream.py) — 真实分片在终帧之前交付、私有字段隔离和 NDJSON 边界。
    - [test\_provider\_planning.py](unit/model_gateway/test_provider_planning.py) — 模型 provider 注册、配置投影、profile 编译与材料准入计划的闭集和不可变性测试。
    - [test\_provider\_runtime.py](unit/model_gateway/test_provider_runtime.py) — 模型 provider 的启动/调用/关闭 deadline、并发、取消语义和 Gateway 结果映射测试。
    - [test\_provider\_startup\_ownership.py](unit/model_gateway/test_provider_startup_ownership.py) — 提供方工厂交付后的准备失败、控制流和迟到关闭归属；不依赖具体模型、HTTP 或真实服务。
    - [test\_resource\_admission.py](unit/model_gateway/test_resource_admission.py) — 真实 asyncio 资源许可的容量、排队与迟到清理窗口。
    - [test\_vllm\_protocol.py](unit/model_gateway/test_vllm_protocol.py) — vLLM 精确分词、流式正文、工具续接及零生成拒绝的边界测试。
    - [test\_vllm\_stream.py](unit/model_gateway/test_vllm_stream.py) — vLLM 流终态、严格 JSON 和工具身份不能因分片而失去验证。
  - **[plugins/](unit/plugins)**
    - **[ocr/](unit/plugins/ocr)**
      - [test\_ocr\_evaluation.py](unit/plugins/ocr/test_ocr_evaluation.py) — OCR 计分拒绝有歧义的输入，保留实际列位置及失败、缺失和多识别。
      - [test\_parser.py](unit/plugins/ocr/test_parser.py) — OCR 表格和阅读顺序验证使用自制输入，不把模型预测当成标准答案。
      - [test\_provider.py](unit/plugins/ocr/test_provider.py) — 经真实 PluginManager 与受控传输执行单图；推理响应与容量放行使用可控替身。
      - [test\_vision.py](unit/plugins/ocr/test_vision.py) — 视觉 OCR 使用真实受控传输与容量许可，只有推理响应为合成数据。
    - [test\_admission\_barrier.py](unit/plugins/test_admission_barrier.py) — 管理受理即关闭准入，慢授权和并发排队不能抢过有效停用或刷新屏障。
    - [test\_catalog\_publication.py](unit/plugins/test_catalog_publication.py) — 完整目录在资源发布前满足实际控制响应和实例模型输入预算。
    - [test\_configuration\_control.py](unit/plugins/test_configuration_control.py) — 插件受管配置、持久回执与控制派发测试；文件安全底层由既有专门用例验证。
    - [test\_host\_inputs.py](unit/plugins/test_host_inputs.py) — 验证宿主输入、持久策略和模型可调用声明，不依赖 OCR 名称过滤。
    - [test\_management\_cli.py](unit/plugins/test_management_cli.py) — 管理 CLI 验证宿主 CAS、幂等回执与绑定命令名，不依赖真实 Docker 或后台服务。
    - [test\_manager.py](unit/plugins/test_manager.py) — 插件生命周期、原轮合同和并发准入的行为测试；使用可控资源验证真实转换顺序。
    - [test\_mcp\_configuration.py](unit/plugins/test_mcp_configuration.py) — MCP 部署与实例策略交集的真实入口，覆盖越权、身份及零副作用边界。
    - [test\_mcp\_profile.py](unit/plugins/test_mcp_profile.py) — MCP 目录绑定、完整结果与运行配置的严格边界。
    - [test\_mcp\_runtime\_limits.py](unit/plugins/test_mcp_runtime_limits.py) — 原轮预算、管理截止和资源队列在真实异步边界上的行为。
    - [test\_message\_selection.py](unit/plugins/test_message_selection.py) — 消息选择冻结实际工具上限，权限依赖和历史合同不能被目录更新绕过。
    - [test\_ocr\_configuration.py](unit/plugins/test_ocr_configuration.py) — OCR 两类管理操作共用权威修订，字段所有权在 HTTP 与 CLI 之外仍有效。
    - [test\_probe.py](unit/plugins/test_probe.py) — 元数据探测的独立所有权、截止和持久回执；资源门闩验证清理后才交付成功。
    - [test\_resource\_ownership.py](unit/plugins/test_resource_ownership.py) — 插件忽略取消时仍必须保持硬截止和唯一资源所有权，不把迟到结果用于原调用。
    - [test\_runtime\_catalog.py](unit/plugins/test_runtime_catalog.py) — 实际插件目录证明绑定控制实例和动态权限，转换中的资源不能导出稳定证明。
    - [test\_task\_bridge.py](unit/plugins/test_task_bridge.py) — 原轮工具合同恢复与插件结果采用；控制定义和当前授权不能被隐式扩张。
  - **[runtime/](unit/runtime)**
    - [caddy-workbench.json](unit/runtime/caddy-workbench.json) — 记录工作台网关配置经 Caddy 转换的结构，用于检验同源路由、代理范围和访问限制。
    - [test\_agent\_contract\_validation\_branches.py](unit/runtime/test_agent_contract_validation_branches.py) — 中立契约通用配置、凭证、不可变对象与公开文本的失败关闭测试。
    - [test\_agent\_contracts.py](unit/runtime/test_agent_contracts.py) — 中立 agent\_contracts 稳定 DTO 单元测试。
    - [test\_backend\_maintenance\_probe.py](unit/runtime/test_backend_maintenance_probe.py) — 工作台维护命令只通过回环探测存活及就绪，禁止带入用户身份。
    - [test\_backend\_runtime\_source.py](unit/runtime/test_backend_runtime_source.py) — 角色镜像运行源码闭包的安全行为测试。
    - [test\_caddy\_adapted\_config.py](unit/runtime/test_caddy_adapted_config.py) — 核对 Caddy 适配结果中的监听、业务反向代理及访问日志字段。
    - [test\_ci\_evidence\_checkpoint.py](unit/runtime/test_ci_evidence_checkpoint.py) — 验证完整 CI 证据传递的身份、边界、现场信息过滤及独立报告消费。
    - [test\_ci\_postgres.py](unit/runtime/test_ci_postgres.py) — 验证 CI 数据库与物理集群隔离、备份客户端身份及本轮资源回收边界。
    - [test\_ci\_report\_bundle.py](unit/runtime/test_ci_report_bundle.py) — 用小型真实报告验证产品摘要的字段披露、身份、失败状态、体积预算和上传接线。
    - [test\_compose\_runtime\_contract\_helpers.py](unit/runtime/test_compose_runtime_contract_helpers.py) — Compose 部署合同的路径、JSON、URL、标量和宿主文件边界测试。
    - [test\_compose\_transport\_runtime.py](unit/runtime/test_compose_transport_runtime.py) — 公开容器只在归属与 MSS 均闭合时启动；撤销不能把未知消费者当成已停止。
    - [test\_console.py](unit/runtime/test_console.py) — 重定向 stdout 使用窄字符集时，中文状态输出仍保持 UTF-8。
    - [test\_container\_ci\_evidence.py](unit/runtime/test_container_ci_evidence.py) — Docker inspect 收窄、operations 离线边界与真实角色镜像 CI 接线测试。
    - [test\_core\_contracts.py](unit/runtime/test_core_contracts.py) — 运行链实际消费的提供方契约安全引用测试。
    - [test\_coverage\_report.py](unit/runtime/test_coverage_report.py) — Python 覆盖率报告的文件闭集与计数完整性测试。
    - [test\_database\_descriptions.py](unit/runtime/test_database_descriptions.py) — 说明资源的准确定位、覆盖差异及离线检索，不以字段数量或汉字匹配代替语义复核。
    - [test\_dependency\_boundaries.py](unit/runtime/test_dependency_boundaries.py) — 稳定依赖、验证范围与安全出站边界测试。
    - [test\_diagnostic\_contract.py](unit/runtime/test_diagnostic_contract.py) — 中央诊断合同、凭据脱敏与异常证据测试。
    - [test\_edge\_security\_install.py](unit/runtime/test_edge_security_install.py) — 边缘宿主安装闭集、策略渲染和原子文件发布测试。
    - [test\_edge\_security\_pki.py](unit/runtime/test_edge_security_pki.py) — 离线根 CA、生产 CSR 签发和标准 TLS 证书语义测试。
    - [test\_edge\_security\_runtime.py](unit/runtime/test_edge_security_runtime.py) — 边缘 TLS/ACL 策略、Docker 容器身份和 systemd 生命周期的失败关闭测试。
    - [test\_exception\_boundary.py](unit/runtime/test_exception_boundary.py) — 第三方异常捕获边界的控制流与脱敏回归测试。
    - [test\_frontend\_validation\_processes.py](unit/runtime/test_frontend_validation_processes.py) — 验证前端准出的报告路径、npm 环境与跨进程锁所有权。
    - [test\_health.py](unit/runtime/test_health.py) — 健康与就绪接口的响应、依赖诊断及 FastAPI 生命周期资源收放测试。
    - [test\_http\_boundary.py](unit/runtime/test_http_boundary.py) — HTTP 生命周期、SSE/断连、字节完整性、统一错误响应体与 framing 边界测试。
    - [test\_instance\_management.py](unit/runtime/test_instance_management.py) — 实例管理与原生安装的单入口检查。
    - [test\_junit\_evidence.py](unit/runtime/test_junit_evidence.py) — 验证共享 JUnit 证据快照的稳定读取、不可变语义与主动内容拒绝边界。
    - [test\_local\_test\_resources.py](unit/runtime/test_local_test_resources.py) — 验证资源选择不启动数据库、保留参数维度并准确汇总按文件或资源分工的 worker 证据。
    - [test\_logging\_governance.py](unit/runtime/test_logging_governance.py) — 统一诊断日志、凭据脱敏、异常证据与 fail-open 行为测试。
    - [test\_material\_readiness\_governance.py](unit/runtime/test_material_readiness_governance.py) — 材料准入最小运行契约与严格策略加载回归测试。
    - [test\_network\_boundary\_process\_analysis.py](unit/runtime/test_network_boundary_process_analysis.py) — 进程网络检查的按需准备、完整 AST 输入与拒绝语义回归。
    - [test\_network\_boundary\_static\_evaluator.py](unit/runtime/test_network_boundary_static_evaluator.py) — 验证网络客户端治理器的符号、别名和静态命令求值边界。
    - [test\_network\_boundary\_symbol\_resolution.py](unit/runtime/test_network_boundary_symbol_resolution.py) — 仓库符号解析的前缀遮蔽、重导出和索引遍历成本回归。
    - [test\_observability\_health.py](unit/runtime/test_observability_health.py) — 观测 emitter、自身健康累计、饱和边界与 readiness 安全投影测试。
    - [test\_postgres\_test\_resources.py](unit/runtime/test_postgres_test_resources.py) — 测试 PostgreSQL 资源用途、跨 worker 隔离及物理清理前的只读真实身份门槛。
    - [test\_public\_surface\_policy.py](unit/runtime/test_public_surface_policy.py) — 核对公开操作、请求权限以及 OpenAPI 和 ASGI 注册路由的发布范围。
    - [test\_pytest\_node\_id\_governance.py](unit/runtime/test_pytest_node_id_governance.py) — 验证 pytest 节点 ID 的敏感形态、脱敏计数与执行类别分配。
    - [test\_release\_identity.py](unit/runtime/test_release_identity.py) — 发布身份解析、派生同步与运行合同一致性测试。
    - [test\_release\_transfer.py](unit/runtime/test_release_transfer.py) — 在受控 HTTP 边界验证大型发行附件的流传输、精确大小和源文件稳定性。
    - [test\_repository\_files.py](unit/runtime/test_repository_files.py) — 仓库布局与候选文件发现测试。
    - [test\_repository\_outputs.py](unit/runtime/test_repository_outputs.py) — 仓库生成输出无链接读取与原子写入边界测试。
    - [test\_runtime\_contract\_boundaries.py](unit/runtime/test_runtime_contract_boundaries.py) — 应用错误响应、会话持久 JSON、诊断日志和资源生命周期测试。
    - [test\_runtime\_directory\_layout.py](unit/runtime/test_runtime_directory_layout.py) — 本地运行目录真源、派生子路径与脚本投影测试。
    - [test\_runtime\_readiness.py](unit/runtime/test_runtime_readiness.py) — 运行时 readiness 聚合与维护生命周期负向测试。
    - [test\_runtime\_topology\_contract.py](unit/runtime/test_runtime_topology_contract.py) — 单机运行拓扑、候选 bridge 地址分配及当前 Schema 加载边界测试。
    - [test\_runtime\_volume\_layout.py](unit/runtime/test_runtime_volume_layout.py) — 宿主运行目录、租约与初始化边界的安全合同测试。
    - [test\_runtime\_volume\_layout\_portable\_contract.py](unit/runtime/test_runtime_volume_layout_portable_contract.py) — 验证运行卷目录合同的跨平台纯解析与 CLI 调度边界。
    - [test\_runtime\_volume\_lock\_contracts.py](unit/runtime/test_runtime_volume_lock_contracts.py) — 跨平台验证运行与维护租约的纯锁语义及失败关闭边界。
    - [test\_source\_archive.py](unit/runtime/test_source_archive.py) — 无 Git 源码包的离线构建身份和完整性回归。
    - [test\_supply\_chain\_lock.py](unit/runtime/test_supply_chain_lock.py) — 统一供应链锁定清单的闭集、格式和真实消费者一致性测试。
    - [test\_tls\_edge\_probe.py](unit/runtime/test_tls_edge_probe.py) — 验证无凭据 TLS 边缘探针与证书材料状态的闭合边界。
    - [test\_toolchain\_identity.py](unit/runtime/test_toolchain_identity.py) — 统一工具链版本派生、标准元数据同步和动态消费者测试。
    - [test\_type\_escape\_policy.py](unit/runtime/test_type_escape_policy.py) — 生产类型逃逸、检查关闭与测试 ignore 精确代码规则。
    - [test\_validate\_local\_process\_boundaries.py](unit/runtime/test_validate_local_process_boundaries.py) — 验证本地准出脚本的源码摘要、后端准备、证据目录与进程状态恢复。
    - [validation\_process\_test\_support.py](unit/runtime/validation_process_test_support.py) — 提供本地准出进程用例共用的 PowerShell 入口、输出捕获与脚本路径。
  - **[runtime\_control/](unit/runtime_control)**
    - [test\_capacity.py](unit/runtime_control/test_capacity.py) — 用独立 Linux 进程和实际 flock 验证共享容量、原截止和只读绑定身份。
    - [test\_container\_identity.py](unit/runtime_control/test_container_identity.py) — 验证 Linux cgroup 记录只绑定到一个精确的 Docker 容器身份。
    - [test\_docker\_executor.py](unit/runtime_control/test_docker_executor.py) — 验证通用 Docker 执行器对无网络与静态地址的精确 create/inspect 合同。
  - **[safe\_upstream/](unit/safe_upstream)**
    - [stream\_support.py](unit/safe_upstream/stream_support.py) — 用事件控制 HTTP 正文和关闭次序的异步响应流与传输替身。
    - [test\_binary.py](unit/safe_upstream/test_binary.py) — 二进制与图片 JSON 沿用同一地址、截止和响应清理边界，普通 JSON 保持原请求上限。
    - [test\_business\_sse.py](unit/safe_upstream/test_business_sse.py) — 业务 SSE 的分片、预算、认证及取消关闭测试，不依赖真实网络。
    - [test\_network\_runtime\_boundaries.py](unit/safe_upstream/test_network_runtime_boundaries.py) — URL 出站安全关键边界的负向回归测试。
    - [test\_safe\_upstream\_json\_client.py](unit/safe_upstream/test_safe_upstream_json_client.py) — 统一安全上游 JSON 客户端负向与传输契约测试。
    - [test\_sdk\_http.py](unit/safe_upstream/test_sdk_http.py) — 协议 SDK 出站传输复用固定 IP 安全边界，测试不建立真实网络连接。
    - [test\_upstream\_readiness.py](unit/safe_upstream/test_upstream_readiness.py) — 可选上游 readiness 脱敏、降级与资源关闭测试。
  - **[settings/](unit/settings)**
    - [test\_configuration\_reference\_generator.py](unit/settings/test_configuration_reference_generator.py) — 运行配置参考生成器的闭包、格式与漂移语义测试。
    - [test\_runtime\_config\_boundaries.py](unit/settings/test_runtime_config_boundaries.py) — 运行配置唯一入口的高风险失败关闭分支测试。
    - [test\_runtime\_config\_metadata.py](unit/settings/test_runtime_config_metadata.py) — 运行配置职责、输入语义与本地路径真源测试。
    - [test\_runtime\_config\_preflight.py](unit/settings/test_runtime_config_preflight.py) — 当前单实例 Compose、登记 Secret 与 Settings 统一预检测试。
    - [test\_runtime\_config\_preflight\_helpers.py](unit/settings/test_runtime_config_preflight_helpers.py) — 运行配置预检的 Secret 投影、文件读取、错误归一和 CLI 边界测试。
    - [test\_settings\_security.py](unit/settings/test_settings_security.py) — 工作台实例只接受明确登记的访问来源和页面监听。
    - [test\_start\_runtime\_config.py](unit/settings/test_start_runtime_config.py) — Settings 环境加载、Secret 文件、元数据投影、诊断脱敏与 Uvicorn 启动边界测试。
  - **[storage/](unit/storage)**
    - [storage\_test\_support.py](unit/storage/storage_test_support.py) — 会话存储测试共用的稳定业务对象构造器。
    - [test\_application\_schema.py](unit/storage/test_application_schema.py) — 应用各域的 DDL 原文字节身份和安装版本来源。
    - [test\_async\_io\_boundary.py](unit/storage/test_async_io_boundary.py) — 验证异步存储与维护任务的线程边界、等待和取消。
    - [test\_atomic\_file\_publish.py](unit/storage/test_atomic_file_publish.py) — 受控私密文件禁止覆盖发布边界的单元测试。
    - [test\_blocking\_io\_runner.py](unit/storage/test_blocking_io_runner.py) — 有界阻塞 I/O 执行器的容量、取消、资源退出和关闭行为。
    - [test\_conversation\_recycle.py](unit/storage/test_conversation_recycle.py) — 受控时钟覆盖回收事务的身份、期限、恢复幂等和清理竞争，不真实等待七天。
    - [test\_conversation\_storage\_boundaries.py](unit/storage/test_conversation_storage_boundaries.py) — 在进程内核对会话行、历史预览和附件分块的恢复校验。
    - [test\_durable\_timestamp\_integrity.py](unit/storage/test_durable_timestamp_integrity.py) — UTC 整数微秒的精确往返与损坏值的脱敏定位。
    - [test\_evaluation\_postgres\_lifecycle.py](unit/storage/test_evaluation_postgres_lifecycle.py) — 评测暂存生命周期的未知结果 fence 与禁止备份边界，不把故障注入当成物理擦除证据。
    - [test\_managed\_artifact\_contracts.py](unit/storage/test_managed_artifact_contracts.py) — 受管文件制品目录、命名与写入/清理共享合同测试。
    - [test\_ocr\_ledger.py](unit/storage/test_ocr_ledger.py) — OCR 治理记录与会话共存；真实文件认证和恢复撤销语义不依赖数据库替身。
    - [test\_postgres\_backup.py](unit/storage/test_postgres_backup.py) — 验证真实加密/归档边界与隔离PostgreSQL全量备份，不用SQL或工具结果替身冒充数据库。
    - [test\_postgres\_backup\_catalog.py](unit/storage/test_postgres_backup_catalog.py) — PG备份catalog的身份闭集与删除CAS；工具可恢复性在独立真实PG测试证明。
    - [test\_postgres\_backup\_host.py](unit/storage/test_postgres_backup_host.py) — 备份宿主编排的关闭与恢复边界；命令执行替身不创建或停止真实服务。
    - [test\_postgres\_backup\_publication.py](unit/storage/test_postgres_backup_publication.py) — 用真实PG状态验证发布门禁；这里不替代独立物理恢复启动用例。
    - [test\_postgres\_binding.py](unit/storage/test_postgres_binding.py) — 验证数据库实例绑定、凭据隔离和无损 UTC 微秒合同。
    - [test\_private\_files.py](unit/storage/test_private_files.py) — provider 凭证私密文件与组合根投影的安全契约测试。
    - [test\_read\_snapshot.py](unit/storage/test_read_snapshot.py) — 原生 PostgreSQL 只读事务跨查询必须保持同一 revision 快照。
    - [test\_request\_governance.py](unit/storage/test_request_governance.py) — 覆盖请求治理的阈值、双后端时钟边界与租约生命周期。
    - [test\_restore\_validation.py](unit/storage/test_restore_validation.py) — 恢复回执与治理前置的真实判定；只替换数据库 I/O，不声明物理恢复已经运行。
    - [test\_revocation\_ledger.py](unit/storage/test_revocation_ledger.py) — 验证当前撤权账本的认证、谱系绑定和不可覆盖初始化。
    - [test\_storage\_backup\_atomic\_publish.py](unit/storage/test_storage_backup_atomic_publish.py) — PG 加密备份发布碰撞及提交结果未知时保留既有制品，恢复不覆盖目标。
    - [test\_storage\_backup\_invariants.py](unit/storage/test_storage_backup_invariants.py) — PostgreSQL 备份的密钥、峰值容量、原始字节和异常后明文清理不变量。
    - [test\_storage\_generation\_cli.py](unit/storage/test_storage_generation_cli.py) — PG 管理 CLI 只接受显式登记配置；解析失败不会猜测活动实例或回显凭据。
    - [test\_storage\_generation\_models.py](unit/storage/test_storage_generation_models.py) — 验证 PostgreSQL 代次协议的职责集合、来源摘要、数据库身份及发布恢复状态。
    - [test\_storage\_generation\_persistence.py](unit/storage/test_storage_generation_persistence.py) — 应用存储代次状态文件的摘要、CAS、互斥与原子失败测试。
    - [test\_storage\_governance.py](unit/storage/test_storage_governance.py) — 验证存储策略、容量就绪状态和维护失败的公开原因。
    - [test\_storage\_purge.py](unit/storage/test_storage_purge.py) — 运行时存储维护与系统受管文件清理的失败关闭测试。
    - [test\_storage\_recovery.py](unit/storage/test_storage_recovery.py) — 外部治理账本的密码学/原子文件合同及真实PostgreSQL恢复失败关闭。
    - [test\_storage\_security\_boundaries.py](unit/storage/test_storage_security_boundaries.py) — 存储备份、墓碑和通用本地路径边界的篡改与失败关闭测试。
    - [test\_windows\_acl.py](unit/storage/test_windows_acl.py) — Windows 备份密钥 DACL 的纯策略与真实文件权限验证。
  - **[tasks/](unit/tasks)**
    - [\_\_init\_\_.py](unit/tasks/__init__.py) — 认知任务的局部行为测试，不启动服务或调用真实模型。
    - [conftest.py](unit/tasks/conftest.py) — 任务持久化测试的 PostgreSQL 准备范围。
    - [identity\_support.py](unit/tasks/identity_support.py) — 隔离测试中区分浏览器会话与持续生效的账号授权。
    - [memory\_answer\_stream.py](unit/tasks/memory_answer_stream.py) — 执行器测试的纯内存正文流替身；数据库事务与并发由 PostgreSQL 集成测试验证。
    - [support.py](unit/tasks/support.py) — 任务测试的可控时钟、CAS 存储和脚本模型；所有外部等待由测试显式释放。
    - [test\_agent\_policy.py](unit/tasks/test_agent_policy.py) — 智能体对资料、使用者偏好和执行资源只能施加上限。
    - [test\_answer\_draft.py](unit/tasks/test_answer_draft.py) — 草稿的公开前检查与合批边界；检测失败不能依赖撤回已泄露内容。
    - [test\_answer\_evidence.py](unit/tasks/test_answer_evidence.py) — 显式引文与派生数值由原记录校验；自由正文语义不冒充机械验证。
    - [test\_answer\_transport.py](unit/tasks/test_answer_transport.py) — 正文 SSE 的发送前错误、逐帧授权、终态与有界慢连接。
    - [test\_attachment\_access.py](unit/tasks/test_attachment_access.py) — 首读权限在真实任务入口和补答事务之间传递，模型不能替用户批准。
    - [test\_attachment\_coverage.py](unit/tasks/test_attachment_coverage.py) — 正文窗口、图片回执与答案采用的来源各自保留真实范围。
    - [test\_attachment\_summary.py](unit/tasks/test_attachment_summary.py) — 附件摘要经正文拒绝和容量恢复后，声明、原文与原轮交付保持一致。
    - [test\_authorization\_diagnostics.py](unit/tasks/test_authorization_diagnostics.py) — 任务授权不可用诊断保持内部可定位且不泄露异常正文。
    - [test\_branch\_delivery.py](unit/tasks/test_branch_delivery.py) — 协作交付不能默默丢失缺项说明，也不能继续采用相冲突的日历断言。
    - [test\_business\_tools.py](unit/tasks/test_business_tools.py) — 自然日期工具按任务时钟和用户时区生成可核验的时间引用。
    - [test\_calculator.py](unit/tasks/test_calculator.py) — 验证数值来源、单位和有限十进制边界，不把模型常数冒充原文事实。
    - [test\_clarification\_replay.py](unit/tasks/test_clarification_replay.py) — 重放补答后重复追问、追问误完成的三轮记录，验证纠正、恢复和正常澄清边界。
    - [test\_collaboration.py](unit/tasks/test_collaboration.py) — 协作图服务端校验、分支范围及故障决策。
    - [test\_context\_capacity.py](unit/tasks/test_context_capacity.py) — 完整观察经原生请求到达模型；UTF-8 容量与明确回读不损坏来源和事实。
    - [test\_context\_projection.py](unit/tasks/test_context_projection.py) — 原生请求只投影模型可见事实；私有来源库存和界面产物不进入模型消息。
    - [test\_delegation.py](unit/tasks/test_delegation.py) — 委派使用原生子任务生命周期，根任务掌握范围、结果采用和取消。
    - [test\_document\_delivery.py](unit/tasks/test_document_delivery.py) — 核验文档生成、标题与源码、原件选取和文件引用位置。
    - [test\_execution\_deadline.py](unit/tasks/test_execution_deadline.py) — 真实任务受理及补答共同遵守宿主作业的外层截止。
    - [test\_execution\_identity.py](unit/tasks/test_execution_identity.py) — 检查任务委托、当前工作台成员权限与前台会话的独立生命周期。
    - [test\_identity\_cache.py](unit/tasks/test_identity_cache.py) — 当前身份缓存有界且不缓存授权结论；淘汰任务通过非秘密原身份引用重新核验。
    - [test\_knowledge\_failures.py](unit/tasks/test_knowledge_failures.py) — 知识查询原因穿过真实工具、任务适配、有限恢复和持久投影，不改变原轮身份。
    - [test\_model\_configuration.py](unit/tasks/test_model_configuration.py) — 任务受理冻结实例策略，重放和恢复不受后续管理员修改影响。
    - [test\_model\_dispatch\_phase.py](unit/tasks/test_model_dispatch_phase.py) — 子任务保留外呼记录；只有提供方已证明零生成的预检结论能闭合登记。
    - [test\_native\_model\_context\_contracts.py](unit/tasks/test_native_model_context_contracts.py) — 当前原生请求保留引用事实，并把历史当作受限业务背景。
    - [test\_observation\_calls.py](unit/tasks/test_observation_calls.py) — 原生已执行参数从唯一任务日志投影；观察与授权、范围及子任务身份同进退。
    - [test\_observation\_paging.py](unit/tasks/test_observation_paging.py) — 密集数值观察经原生 ModelRequest 分页；回读只引用唯一原日志并重查授权。
    - [test\_persisted\_task\_rows.py](unit/tasks/test_persisted_task_rows.py) — 任务、执行轮、步骤及回执的持久形状和元数据投影。
    - [test\_planning.py](unit/tasks/test_planning.py) — 模型建议不具有工具、授权、任务身份和关键性控制权。
    - [test\_recovery.py](unit/tasks/test_recovery.py) — 暂时依赖失败按原预算恢复；续接只采用持久观察，不自动重放未知模型调用。
    - [test\_result\_cards.py](unit/tasks/test_result_cards.py) — 任务观察只能通过受类型约束的展示产物投影业务卡片。
    - [test\_runner.py](unit/tasks/test_runner.py) — 验证任务通过真实观察再规划、共享预算及取消/恢复边界，而非只匹配实现细节。
    - [test\_schema\_process.py](unit/tasks/test_schema_process.py) — 外部 Schema 子进程的就绪协议、分段时限和缓存边界。
    - [test\_service.py](unit/tasks/test_service.py) — 后台任务独立于前台连接预算和派发上下文，明确继续才增加执行轮。
    - [test\_time\_calibration.py](unit/tasks/test_time_calibration.py) — 时间策略、每次调用的真实时点及无输出审核的应用行为。
    - [test\_tool\_catalog.py](unit/tasks/test_tool_catalog.py) — 验证唯一工具目录的不可变定义、选择闭包与实际参数边界。
    - [test\_tool\_management.py](unit/tasks/test_tool_management.py) — 验证管理输出与生产目录同源、进程样本失效及只读 CLI 行为。
    - [test\_tool\_result\_access.py](unit/tasks/test_tool_result_access.py) — 公开结果读取在正文加载前核归属、原轮操作上限和当前权限，停用插件不参与历史读取。
    - [test\_tool\_result\_payload.py](unit/tasks/test_tool_result_payload.py) — 完整结果只在显式分页中进入模型；缺失结果的拒绝与容量边界不依赖数据库。
    - [test\_tool\_unavailability.py](unit/tasks/test_tool_unavailability.py) — 以真实任务装配验证不可用收敛、持久恢复和来源边界，不依赖模型或数据库服务。
    - [test\_upload\_questions.py](unit/tasks/test_upload_questions.py) — 上传资料的可读性、发布方式和撤权状态共同决定任务是否继续等待。
- [\_\_init\_\_.py](__init__.py) — 使共享 test support 可通过 `tests.*` 导入，不重导出 fixture 或承载测试收集逻辑。
- [business\_audit\_test\_support.py](business_audit_test_support.py) — 测试直接写会话 Store 时使用的完整业务审计构造器。
- [ci\_postgres.py](ci_postgres.py) — 为 GitHub 托管运行器创建仅属于本轮的真实 PostgreSQL 测试集群。
- [ci\_privileged.py](ci_privileged.py) — 为真实 root 及降权边界复制独立测试运行环境，不改变 runner 缓存或普通测试环境。
- [conftest.py](conftest.py) — pytest 异步后端、测试类别与平台安全 fixture 配置。
- [general\_plugin\_support.py](general_plugin_support.py) — 独立测试插件提供两项只读操作和一套有时间戳的报告目录，不进入部署登记。
- [identity\_access\_test\_support.py](identity_access_test_support.py) — 创建本地账户与工作台分区的可信请求上下文。
- [import\_preparation\_test\_support.py](import_preparation_test_support.py) — 按函数生命周期提供导入交接与并发发布测试共用的真实临时包及权限条件。
- [json\_test\_support.py](json_test_support.py) — JSON 与 HTTP 响应测试共用的运行时结构收窄。
- [knowledge\_test\_support.py](knowledge_test_support.py) — 为非知识路径测试补齐显式拒绝的知识端口，意外分流必须立刻失败。
- [mcp\_test\_support.py](mcp_test_support.py) — 为 MCP 行为测试组合完整的部署准入与实例策略，所有材料均为合成值。
- [negative\_boundary\_test\_support.py](negative_boundary_test_support.py) — 负向边界测试共用的动态调用适配器。
- [ocr\_test\_support.py](ocr_test_support.py) — OCR 测试共享身份、图片请求、真实插件与存储生命周期。
- [plugin\_test\_support.py](plugin_test_support.py) — 插件生命周期、调用授权与私密配置测试共享的可控资源和合成构造器。
- [postgres\_resources.py](postgres_resources.py) — 区分测试数据库与独占集群，核对拓扑、真实集群身份和物理数据目录。
- [postgres\_schema\_snapshots.py](postgres_schema_snapshots.py) — 从独立安装的 PostgreSQL 模板还原业务测试库的结构、权限与初始数据。
- [postgres\_store\_fixtures.py](postgres_store_fixtures.py) — 为正式应用测试选择 PostgreSQL 部署范围，并按需启动核心连接池和会话仓储。
- [postgres\_test\_support.py](postgres_test_support.py) — 真实 PostgreSQL 测试的实例绑定与重建 fixture，不提供内存 SQL 替身或隐式跳过。
- [repository\_test\_support.py](repository_test_support.py) — 测试仓库根定位与临时仓库文件物化入口。
- [resource\_selection.py](resource_selection.py) — 按真实资源依赖选择本地测试；覆盖率开关不决定是否要求 PostgreSQL。
- [security\_value\_test\_support.py](security_value_test_support.py) — 安全测试共用的合成 HTTP(S) URL 与假签名 JWT 样本。
- [settings\_test\_support.py](settings_test_support.py) — 提供仅依赖本地工作台的测试配置。
- [tls\_test\_support.py](tls_test_support.py) — 测试专用自签根 CA 材料构造器。
- [workbench\_catalog\_test\_support.py](workbench_catalog_test_support.py) — 工作台测试使用的知识目录页、会话与当前权限快照。
- [workbench\_postgres\_test\_support.py](workbench_postgres_test_support.py) — 工作台 PostgreSQL 测试共用上传文件根、结构登记异常和查询断言。
- [workbench\_upload\_test\_support.py](workbench_upload_test_support.py) — 上传与维护共同使用的合成文件流和上传请求，不读取真实业务文件。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
