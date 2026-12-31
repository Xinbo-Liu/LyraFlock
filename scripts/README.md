# scripts 工程与运维脚本

这里的脚本分别用于检查代码、准备发布文件和维护运行中的实例。选用命令前，请先确认手头的是完整源码、标准包，还是已经安装好的实例。各种环境的使用条件见[部署入口](../deploy/README.md)。

- **修改源码**　先[按改动选择检查](../docs/governance/writing_conventions.md#按改动选择检查)，再查看[对应脚本](#关键入口)。如果需要完成整套验收，请继续阅读[本地验证脚本](#本地验证脚本)和[证据要求](../tests/README.md#本地完整准出及证据)。
- **准备离线环境**　核对[资产布局](#本地资产布局与资料资格)、[离线资产准备与私有分发](#离线资产准备与私有分发)以及[标准包资源补充](#标准包的资源查询与补充)。
- **维护运行实例**　先确认[宿主安装与运行身份](../deploy/workbench_host/README.md)，再按需查询[导入耗时](#核对导入和发布耗时)、[存储代次](operations/storage_generation/README.md)或[数据库备份](postgres_backup/README.md)。

## 职责

仓库将 `scripts` 标为 `mixed`。类型检查、网络扫描和产品覆盖率覆盖整包，正式镜像只包含角色清单入口静态导入的模块。认证、授权、目录和锁的业务规则由产品代码维护。

- `src/app/filesystem/runtime_volume_locks.py` 供正式启动与存储代次命令使用。它只验证已有目录和锁文件并持有租约。初始化由 `operations/runtime/volume_layout.py` 在受管 root 环境中执行。
- `operations/runtime/backend_maintenance_probe.py` 提供 Compose 健康检查和显式维护探针。`deployment_self_check.py` 在隔离候选网络，用固定样本和候选 PostgreSQL 核对会话、任务和工具链路。
- [工作台接口验证](contracts/verify_workbench.py)核对运行路由、OpenAPI 与基础操作权限映射。MCP 实例登记与中断恢复由 `plugin_transition.py` 使用本实例登记的迁移程序执行。

## 子目录

具体脚本可在页末展开目录查找。`assets/` 和 `release/` 负责离线材料、发布身份和制品。`contracts/`、`docs/` 和 `governance/` 负责契约、派生文档与治理检查。`operations/` 管理实例和容器。`knowledge_base/` 管理导入构建上下文和知识库工具。共用的文件视图、布局与安全读写由 `common/` 提供。

### 核对导入和发布耗时

在工作台宿主用实例的 Python 执行 `python -IB /path/to/import_timings.py /path/to/installation.json --days 7`，
可获取当前授权可读的成功导入、构建和发布各阶段的样本数、P50、P95 及累计秒数。默认检查最近 250 条入口登记，
`--limit` 可调整范围。上传起点取服务端建立暂存的时间，重试沿原文件回溯；暂存清理后可用批次终态计时补算。
已清理的历史记录还可在授权目录最近一页中核对原始导入清单的创建时间。缺少起点的样本仍计入可核对的后续阶段。
导入完成和首次读到预览首屏正文并通过权限复核分别计时。后台按原账户权限观测，缺少可读回执的历史导入仅统计到导入完成。
发布总耗时覆盖首次确认到活动版本核验完成，包含策略要求的人工等待，不包含提问后的模型回答。
另按当前知识实例的导入和构建单元汇总同操作的控制槽等待、绑定核验和资源准备。宿主子阶段与外层业务区间
不相加；缺失日志不计为零。上传与宿主日志各自说明截断或不可读状态。
知识库首次安装见[交付规范](../docs/knowledge_base/contract/specifications/delivery_and_operations.md#数据库基线与安装范围)。
仅在空库初始化，运行时校验目录结构和安全身份。

### 宿主安装前核对

`install_knowledge_linux.py` 与 `install_workbench_linux.py` 固定本次配置、候选 wheel 与实例资源，通过预检后按同一选择加锁装配。子进程核验摘要及配置。工作台应用来自选定的 wheel，宿主工具按安装清单管理。具体顺序、维护锁和失败处理见[工作台安装与维护](../deploy/workbench_host/README.md)。

首次以 root 执行代码前，从可信宿主 shell 核验完整源码、路径归属和制品身份。源码由 root 持有，不允许组或其他用户写入、链接或路径重定向。知识安装配置与制品清单的 `source_commit` 必须一致。安装器在写入服务前的检查不能替代导入前核验。

- **Git 检出**　使用干净的独立检出，核对实际 HEAD、工作树、角色源码和本地 `.git/` 引用的配置与对象库。条件 include 以及缺失 include 的现存父目录也必须受信。
- **项目导出的源码 ZIP**　保留 `release/source-manifest.json` 和文件原始字节，由[源码包校验](common/source_archive.py)核对完整清单。要求 Git 身份的部署控制面仍须使用[受信 Git 检出](../docs/governance/source_bundle_delivery.md#源码身份与验证范围)。

候选 wheel 每次读取均重新固定当前文件、manifest 和 inventory，并将同一份字节的 SHA-256 与三个
登记摘要逐一比较。完整字节及解包限额相同的成功解包仅保留最近一份只读成员快照；路径、文件信任与
清单身份不缓存，输入字节或单成员/总解包限额变化仍重新核验全部 ZIP 成员和 RECORD。失败不缓存。

脚本职责来自 README 人工正文、模块 docstring 和机器格式身份。README 的 v2 marker 区由生成器从 Git 视图动态发现文件和子目录，`partial-generated` 导航提供文件职责和子 README 链接。
架构所有权、公开导入面和运行授权由各自的合同定义，完整业务规则由所属校验入口核对。导航以实际 Git 边界为依据，遇到缺失的职责声明须补来源，禁止按文件名猜测。
README 生命周期由首行唯一的规范 HTML 注释声明；重复或错位声明会报错，代码示例不参与判定。
[text_identity.py](common/text_identity.py) 提供 Markdown 物理行切分和路径、展示文字的不可见字符检查。

## 关键入口

请根据修改内容选择检查脚本。发布同步器会检查由版本信息生成的文件。工作台接口检查会比对实际路由和允许的操作范围。
网络访问、对外公开的内容和敏感信息分别由不同脚本检查。完成整套验收还需验证数据库、浏览器和部署环境中实际使用的资源。

```powershell
uv run python -B -m scripts.release.sync_identity --check
uv run python -B -m scripts.docs.sync_configuration_reference --check
uv run python -B -m scripts.docs.sync_operator_cli_reference --check
uv run python -B -m scripts.docs.sync_repository_responsibilities --check
uv run python -B -m scripts.docs.knowledge_base.sync_checksums --check
uv run python -B -m scripts.docs.knowledge_base.check_contracts
uv run python -B -m scripts.release.sync_runtime_configuration_deployment --check
uv run python -B -m scripts.docs.check_document_links
uv run python -B -m scripts.governance.check_network_client_boundary
uv run python -B -m scripts.governance.check_type_escape_policy
uv run python -B -m scripts.contracts.verify_workbench
uv run python -B -m scripts.governance.check_public_surface
uv run python -B -m scripts.operations.runtime.config_preflight --help
uv run python -B -m scripts.operations.storage_generation --help
```

数据库说明包含工作台源码，导入根准备与生成命令见[数据库说明维护](../docs/database_descriptions/README.md#维护与回滚)。

修改活动文件的职责声明或 README 边界后，运行
`uv run python -B -m scripts.docs.sync_repository_responsibilities --write` 一次性同步全部合法生成区；
`--check` 严格只读，本地准出也会调用。冻结或归档 README 只作为终止边界，生成器不解析其叶文件；
生命周期切换时只清理完整合法的生成区，人工正文保持原样。
职责导航读取文件的格式身份和说明元信息；合同内容的完整验证由各自运行与校验入口负责。

修改固定知识库合同的正文或候选锁后，运行
`uv run python -B -m scripts.docs.knowledge_base.sync_checksums --write`
重建 `docs/knowledge_base/contract/SHA256SUMS.txt`。合同检查始终读取固定目录，并要求
`release/current.json#/module_versions/knowledge_base_contract` 与候选锁内部版本一致；历史由 Git 保存。

### GitHub Actions 与提交身份

GitHub Actions 验证通过手工触发，不因 push 自动运行；执行前确认 `HEAD == GITHUB_SHA`。
普通验证与真实镜像验收均按选中模块和锁输入计算传输缓存身份。精确命中时恢复候选字节并跳过 `scripts.assets prepare`；
仅前缀命中或未命中时，prepare 按当前原锁复用已有成员，从声明的上游来源补齐所选缺件。所有路径均由后续 `scripts.assets exec` 按当前锁、manifest、大小和摘要
核验全部选中组。缓存不替代供应链校验，缺件或损坏时拒绝执行。Actions 传输缓存可被清理，不承担永久发行快照的保存职责。只有显式选择 `runtime_images` 才运行真实镜像验收。完整准出的验证层级、报告字段及跨平台证据规则见[测试边界与准出](../tests/README.md#本地完整准出及证据)。

常规源码验证不为每次依赖变更重复发布私有验证包；使用原锁来源和 Actions 缓存，仍逐件校验原摘要。
GitHub 托管 Linux 验证先以 root 执行标记为 `requires_root`、不依赖真实 PostgreSQL 且不属于 `release` 的用例，
保留独立 JUnit 并合并其覆盖率。该阶段的 `ci-root` 资源选择与普通阶段的 `ci-user` 互补，不另列测试节点。
特权 JUnit 必须非空且每项实际通过；其余节点以普通用户在同一个验证任务中执行完整集合。
该任务准备一次 PostgreSQL 测试资源及职责绑定，结束时回收本轮容器、容器匿名卷和网络。
同时依赖 root 与 PostgreSQL 或专项宿主资源的节点仍保留在普通阶段；其 skip 记录不能作为通过证据，须在相应环境补充验收。
静态检查、前端验证、特权与普通 pytest 共用同一次准出；普通 pytest 在特权覆盖率上追加采集，形成完整分支报告。
成功检查点绑定提交、工作流运行及产出尝试，独立报告任务核验这些身份后生成产品摘要。
可选真实镜像验收按当前原锁准备构建资产。普通 runner 准备离线依赖；宿主验收以 root 身份使用同一提交的独立浅克隆和对应的 Buildx 客户端，进入本轮 builder 的网络命名空间核验 MTU 与路由。

工作台接口的定义、类型同步与测试入口见[接口与验证](../src/business_workbench/README.md#接口与验证)。

升级项目模块或工具链版本时只修改 `release/current.json`，再运行
`uv run python -B -m scripts.release.sync_identity --write`。Python/npm 标准元数据及 `.python-version` 取自这份清单。
本地验证通过 `scripts.validation_setup` 同时读取工具链、包布局和依赖用途。CI 的工具链探测通过
`scripts.release.toolchain_identity` 核对同一发布身份。前端从同源接口快照生成请求类型。
修改工作台路由后，从 `frontend/` 执行 `npm run generate:api-types`，再检查差异和运行验证。
后端镜像的 Python 精确三段版本必须与清单一致；外部镜像、Caddy 源码版本与
GitHub Action 的不可变身份由供应链锁文件统一登记，不由发布身份同步器改写。
[Dockerfile 配方检查](release/supply_chain.py)按完整参数及注释模式缓存最近 128 条不可变分词结果，
未引用 `&&` 的计数按完整原文另缓存最多 128 条；引用和转义后的同名 token 分别核对。
缓存不保存文件、镜像身份或整份配方的校验结论；每次验证读取源文件并检查 stage 图和供应链闭包。

修改型运维命令按所属合同核验明确目标和当前身份；涉及状态修订的更新使用期望 revision 与 CAS，
应用 PostgreSQL 首装则核对请求摘要与资源缺席条件。失败时不得根据目录名猜测状态或自动扩大清理范围，
诊断遵循所属输出合同。

`app.filesystem.runtime_volume_locks`、`app.filesystem.posix_directories` 和 backend 运行入口涉及
Compose 启动、storage-generation 维护互斥、healthcheck 与生产镜像源码闭包。按实际受影响边界选择
下列示例中的命令或具体测试节点，分别验证运行卷锁、维护探针和容器文件合同：

```powershell
uv run python -B -m pytest -q tests/unit/runtime/test_runtime_volume_lock_contracts.py
uv run python -B -m pytest -q tests/unit/runtime/test_backend_maintenance_probe.py
uv run python -B -m pytest -q tests/security/test_deploy_container_files.py
```

源码闭包变更使用[对应安全行为用例](../tests/unit/runtime/test_backend_runtime_source.py)核验实际依赖解析与发布。
修改 `scripts.operations.runtime.volume_layout` 时，还需核对 root 初始化约束。

### 本地验证脚本

`validate_local.ps1` 在选定工具和离线资产环境中运行同一条 Windows/Linux 验证链。
资产准备与 `scripts.assets exec` 命令见[离线资产准备与私有分发](#离线资产准备与私有分发)，
测试覆盖范围及报告含义见[测试说明](../tests/README.md#本地完整准出及证据)。

| 参数                   | 用途与约束                                                                                                                                     |
|------------------------|------------------------------------------------------------------------------------------------------------------------------------------------|
| `-EvidenceRoot`        | 保存本次报告；省略时在系统临时目录下生成唯一目录。显式值须为仓库外的新建绝对目录，不能已经存在或经重解析点指向其他位置。                       |
| `-OfflineWheelhouse`   | 本平台开发与知识库 wheel 目录，可相对仓库根；省略时使用已选资产的 `UV_FIND_LINKS`。执行器按当前 `uv.lock` 校验摘要并离线安装。                 |
| `-TestCoverageMode`    | 接受 `full` 或 `none`，默认 `full`；相同资源配置下行为测试集合相同，覆盖率证据区别见[时间与覆盖率](../tests/README.md#时间与覆盖率)。          |
| `-TestResourceProfile` | 接受 `all` 或 `portable`，默认 `all`；`portable` 排除真实 PostgreSQL 用例并输出清单，须补充对应资源的验证；不得与自动准备 CI PostgreSQL 并用。 |
| `-ProvisionCiPostgres` | 仅供 GitHub 托管 Linux 运行器执行特权边界并创建本轮独占 PostgreSQL，结束时回收本轮资源。                                                       |

脚本先执行发布身份、供应链、Ruff、类型策略、生成物和文档检查，再运行 mypy 与 import-linter。
前置检查失败时停止进入高成本行为验证；README 职责漂移输出有界 unified diff。
通过后核对前端依赖，执行前端构建和完整测试，核对 JUnit 并写出阶段报告；这些步骤成功后再运行 pytest，首个测试失败即停止。
所选 pytest 范围、场景及覆盖率证据通过后才继续治理检查。
`portable` 只覆盖当前机器可执行的测试。数据库、Linux、容器及权限相关场景需在相应环境核对实际结果。
执行结果记录在 `pytest-junit.xml`；每种资源范围都写 `test-resources.json`，
以 `localTestResources/v3` 的 `selected`、`requires_postgres`、`excluded` 和 `outcomes` 记录选择、资源依赖、
排除及实际结果。`postgres_resources.database` 与 `postgres_resources.exclusive_cluster` 分别列出数据库级和
物理集群级节点。并行执行时，控制进程汇总各 worker 的节点清单、执行结果和退出状态，写入同一份报告。
报告区分通过、跳过与失败，worker 异常退出会使验证失败。
PostgreSQL 的 v2 用途绑定和实际身份检查见 [测试资源说明](../tests/README.md#时间与覆盖率)。覆盖率报告范围见测试说明。
覆盖率启用时保留 JSON 与分支数据，不重复打印终端明细。GitHub 托管验证使用同一完整入口，
以 `-ProvisionCiPostgres` 准备独占测试资源，固定采集 `full` 覆盖率。

普通与特权 pytest 使用 `--assert=plain` 执行 Python 断言，省去收集时的断言重写；
失败诊断及定向复查方式见[测试说明](../tests/README.md#时间与覆盖率)。
顶层命令显式加载 AnyIO 与 pytest-timeout，采集覆盖率时加载 pytest-cov，并行时加载 pytest-xdist。
Windows 按文件分配给两个 worker。GitHub 托管 Linux 的特权阶段单进程执行，普通阶段在同一 runner
并行运行两个 worker。`main` 独占本轮 PostgreSQL 用途绑定，执行依赖数据库或物理集群的用例。
`portable` 执行其余普通用例。两个分组按 fixture 依赖和资源标记确定，沿用原节点名和覆盖率范围。
其他 Linux 本地运行使用单进程。子 pytest 使用各测试自己的启动参数。

托管 CI 安装冻结依赖时一次性预编译项目虚拟环境中的第三方模块。普通测试和隔离 Python 子进程
可直接读取这些字节码，运行期间禁止向源码及工具资产写入导入缓存。

mypy 增量缓存放在仓库外，按仓库与锁定工具环境隔离。同仓库只允许一个写入进程。环境一致时复用缓存和身份文件，锁或配置变化时轮换缓存。

pytest 通过后，仓库检查依次核对[网络访问边界](governance/check_network_client_boundary.py)、
[工作台接口](contracts/verify_workbench.py)、[公开面](governance/check_public_surface.py)和
[敏感内容](governance/check_sensitive_content.py)。
网络边界对无法形成有限闭集的别名增长明确报告源文件、赋值行或重导出符号，不截断候选路径。
扫描结束时复核输入文件仍保持初始状态；按首个失败项报告的文件和行号定位问题。
执行时长写入 `validation-summary.json` 的 `duration_ms`，不参与结果裁决。
连接信息与宿主名称从本机环境读取，不写入仓库。

### Actions 报告留存

`manual-validation` 的 `validate` 任务先用一天期的小型上传检查存储可用性，再执行完整准出。
成功后通过 [`ci_evidence_checkpoint`](governance/ci_evidence_checkpoint.py) 打包一天期的有界检查点；
独立 `admission-reports` 任务核验并解包，再运行 [`prepare_ci_reports`](governance/prepare_ci_reports.py)，
上传通过校验的单个 ZIP，保留 7 天。
ZIP 只包含 `product-verification.json` 和 `manifest.json`。产品摘要按 `lyraflockProductVerification/v1`
记录已核提交、执行结论、阶段与用例计数、测试资源数量、覆盖率汇总和稳定原因码。
原始 JUnit、用例名称、路径、异常正文、环境值及日志不进入产品附件。一天期检查点只传递报告校验
所需的提交、运行和尝试身份、阶段和用例终态、计数及耗时；覆盖率保留仓库相对文件名、逐文件及总体计数。
检查点不携带宿主属性、覆盖率上下文、覆盖弧或原始数据库；
详细诊断保留在执行现场的原始报告及对应任务日志中。内部检查点的全部 ZIP 成员统一使用 DEFLATE，读取时先核验成员格式再解码清单。

制包前核对提交 SHA、运行编号、重试次数、覆盖率模式、进程退出码和报告阶段结论。
已通过阶段必须具有对应有效报告，未执行阶段不额外要求报告。只有成功且证据完整的运行才标记
`validation_complete=true`；格式损坏、身份冲突或必需报告缺失时阻止上传。
独立调用报告器处理失败回执时，`manifest.json` 记录缺失报告，`validation_complete` 为 `false`。

原始报告和检查点共用 32 MiB 的上限。格式和完整性检查均通过后，程序才会提取所需字段。
展开后的摘要与清单合计不得超过 20 MiB，最终 ZIP 也受同一上限约束。清单记录附件大小和 SHA-256。上传时只使用
已通过检查的 ZIP，关闭二次压缩。摘要如实保留通过、失败和跳过的用例数。交付文件不会改变验证结论。

### 工作台备份与恢复

[备份命令](postgres_backup/README.md)负责应用数据库和登记的文件。全新安装与验证同版本副本的步骤见
[恢复说明](../deploy/OPERATIONS.md#全新安装与同版本恢复)。知识服务的数据库、向量集合及资料文件须同时保全。

### 离线资产准备与私有分发

源码入口为 `python -B -m scripts.assets`，标准包使用同一 `scripts/assets/__main__.py`。两种方式都按入口位置
定位随附代码，初始分派只依赖 Python 3.12.x 标准库和随附模块。源码身份与发布操作按需使用 Git，
本地冻结索引可直接读取。源码选择按
[`assets/catalog.toml`](assets/catalog.toml) 中重复传入的 `--module` 延迟选择原锁；后端、知识库、
工作台前端和工具链不会因一次选择而全部装入。`status` 不带模块时列出可选用途；带模块时重新核验文件。
候选锁中的 `python -m scripts.assets` 仅记录模块入口身份；使用受管解释器执行时始终显式加 `-B`。
`cache-key` 根据所选用途及其锁输入计算 CI 传输缓存身份。工具归档只计入当前目标的归档信息和所引用的版本值，
同内容切换镜像地址可复用缓存。计算缓存身份只读取源码，无需本机资产目录或发行凭据。
缓存精确命中时跳过 `prepare`，执行前由 `exec` 按当前锁完整核验。
`prepare` 取得原件，`exec` 在所选工具及缓存环境执行命令，
`publish` 发布已经完整准备的制品。
Python 原件通过本地 wheel 目录提供；仅执行 `uv sync` 不能保证使用这些原件，因为锁文件还记录
原始下载地址。本地准出和 CI 复用 `scripts/common/backend_dependencies.ps1` 导出冻结依赖、按摘要安装
wheel 和当前项目。工作台的部署与日常操作见
[工作台安装与使用](../deploy/workbench_host/README.md#安装与日常使用)。
重复传入 `--platform` 可在一次发布中覆盖多平台；用途只进入声明支持的平台组合，每个明确选择的用途
必须至少在一个所选平台适用。单平台请求不支持的用途仍直接报错，不静默跳过。
`--module windows/amd64:frontend/workbench` 只选择该平台用途，限定平台必须同时列入 `--platform`；
例如 `--platform windows/amd64 --platform linux/amd64 --module windows/amd64:backend/development --module linux/amd64:backend/components` 可独立选择两组，各自仍按原声明展开依赖，限定符不进入资产身份。

```powershell
python -B -m scripts.assets status
python -B -m scripts.assets prepare --module backend/development --module frontend/workbench --module toolchain/powershell --allow-download
python -B -m scripts.assets exec --module backend/development --module frontend/workbench --module toolchain/powershell -- pwsh -NoProfile -File ./scripts/validate_local.ps1
```

npm 的启动入口位于资产根下的 `.bin/npm`，按所选 Node 和 npm 的实际路径隔离，避免 Windows 批处理入口超过路径限制。
入口仍按内容复核，资产搬移后重新绑定。

Windows 与 Linux 本地均通过当前锁定的 `scripts.assets` 准备工具，再由 `exec` 启动同一验证脚本；
Linux 无系统 `pwsh` 时由所选 `toolchain/powershell` 资产提供，验证脚本自身仍保持离线。

资产 Python 解包树按锁定原件逐成员核验。若项目 `.venv` 以该解释器为基础，受管准出以外的临时测试也须为
整个子进程树设置 `PYTHONDONTWRITEBYTECODE=1`，并用 `uv run python -B -m pytest <目标>`；单独的
`-B` 不会传给测试启动的 Python 子进程，子进程可能改写或新建标准库 `.pyc`，使下次资产核验失败。
使用 `python -I` 时仍须显式加
`-B`，因为隔离模式忽略 `PYTHONDONTWRITEBYTECODE`。
部署有界执行器、工作台维护执行器及资产直接 Python 入口在启动边界固定 `-B`，不依赖调用者的
环境变量。资产 `exec` 在子进程结束后再次逐成员复核原生工具树；任何内容、权限或成员变化都会
使本次执行失败并保留现场，缺失目录也不会在复核阶段重新解包。
完整准出参数由[本地验证脚本](#本地验证脚本)维护，报告含义见[测试说明](../tests/README.md#本地完整准出及证据)。
资产入口只准备和执行显式选定的用途。

设置 `LYRAFLOCK_AGENT_TEST__EVIDENCE_ROOT` 时，前端验证使用仓库外的无链接真实目录，并按阶段核验输出：
`build` 要求构建输出叶尚不存在，由 Vite 创建；`test` 直接读取源码，只检查缓存边界；`serve` 要求已有
真实构建目录。缓存可在同一证据根内复用。构建结束且源码身份未变后发布静态文件清单，不能以预建空目录
或上一轮 `dist` 代替本轮构建。未设置该变量时使用工具默认输出路径。

#### 标准包的资源查询与补充

准备回执的 `locations.package_root` 和 `locations.python` 分别填入 `RELEASE_ROOT`、`DEPLOY_PYTHON`；
`ASSET_ROOT` 使用同一冻结 Profile 的 `OFFLINE_ASSET_ROOT`，位于程序包目录外。`PRODUCT_INDEX` 是同一产品发行的受信
`index.json`，`SOURCE_ASSET_ROOT` 是保存原资源的介质目录。以下命令可以在仓库外执行：

```bash
"$DEPLOY_PYTHON" -IBS "$RELEASE_ROOT/scripts/assets/__main__.py" status \
  --package-root "$RELEASE_ROOT" --asset-root "$ASSET_ROOT" --index "$PRODUCT_INDEX"
"$DEPLOY_PYTHON" -IBS "$RELEASE_ROOT/scripts/assets/__main__.py" prepare \
  --package-root "$RELEASE_ROOT" --asset-root "$ASSET_ROOT" --index "$PRODUCT_INDEX" \
  --source-asset-root "$SOURCE_ASSET_ROOT"
"$DEPLOY_PYTHON" -IBS "$RELEASE_ROOT/scripts/assets/__main__.py" status \
  --package-root "$RELEASE_ROOT" --asset-root "$ASSET_ROOT"
```

包模式只接受 `status` 和 `prepare`，平台、模块及原锁输入全部使用包内冻结选择，不能再传入
`--module`、`--platform`、`--release` 或构建 context。`status` 只读；缺件返回
`incomplete`，不创建资产目录。首次 `prepare --index` 将已绑定索引的原字节保存在现有资产缓存中；
以后可以省略 `--index`，移走索引和原安装介质仍使用稳定包与同一缓存。不同内容的既存索引不会被覆盖。
本地导入不要求 Git、全局 Python/uv、ORAS 或凭据。需要从该产品发行补缺件时，在 `prepare` 中显式
使用 `--online`；ORAS 仅在实际需要时按包内原锁及同一发行的普通附件准备。已损坏内容不会借联网被覆盖。
补件结果只说明资源状态；实例按原准备回执继续部署或导出，业务验收仍由部署控制面执行。

#### 发布制品

维护者在干净、已推送的源码提交中确定平台和用途，准备锁定原件后构建标准包，再发布同一完整组合。
以下示例从源码根执行，在 Linux/amd64 制备管理包；打包命令入口只依赖 Python 3.12.x 标准库。
容器包的预制镜像输入见[产品发行说明](../release/README.md)。
`SOURCE_ROOT` 是干净源码根，`ASSET_ROOT` 是已准备的持久资产根，`PACKAGE_OUTPUT` 是仓库外尚不存在的
`.tar.gz` 输出文件。发布的用途集合须覆盖包内冻结的资源需求，多个标准包可重复传入 `--package`。

```bash
python -B -m scripts.release.standard_package --source-root "$SOURCE_ROOT" --asset-root "$ASSET_ROOT" \
  --output "$PACKAGE_OUTPUT" --module backend/runtime --runtime-mode management
publish_args=(--source-root "$SOURCE_ROOT" --asset-root "$ASSET_ROOT" \
  --platform linux/amd64 --module backend/runtime --package "$PACKAGE_OUTPUT")
python -B -m scripts.assets publish "${publish_args[@]}" --dry-run
python -B -m scripts.assets publish "${publish_args[@]}"
```

`--dry-run` 核验所选本地原件和源码来源，锁定工具仅在私有临时目录展开；预览不访问发布渠道，
也不证明认证、远端可读性或发布成功。正式发布去掉该选项。
发布者应先具备下述仓库和包权限；传输预算需要调整时，在同一参数集合中明确指定。
打包器同时生成独立包描述；发布器验证归档与描述、源码、平台和资源闭包后生成附件记录，不能用任意
文档替代标准包。可选 `--verification-summary` 接受同一源码的可分发验证摘要，保留失败、跳过与未执行
范围；源码验证不自动成为某个二进制包或现场部署的验收结论。

`exec` 本身不运行未选择的阶段，也不安装服务。完整准出执行工作台前端的构建和行为测试；
单用途准备则只选择该用途及其必要依赖。
Docker、GPU 驱动和系统库属于宿主前提，不由此入口临时安装。

#### 联网权限与传输预算

`prepare` 默认从本机补齐缺件。需要联网时，在以下两种来源中选择一种。

| 准备选项           | 缺件来源                                                                                                                |
|--------------------|-------------------------------------------------------------------------------------------------------------------------|
| `--online`         | 当前选定的私有 GitHub Release 及其 GHCR 制品。                                                                          |
| `--allow-download` | 原锁列明的供应链来源，按声明的 URL、镜像引用及摘要核验。CI 的普通验证和真实镜像验收只在资产缓存未精确命中时使用此选项。 |

这两个选项仅供 `prepare` 使用。当前目标、显式来源或按摘要命名的对象与声明不符时，准备直接失败并保留现场。
本地旧组只提供普通文件的位置线索，同名文件内容不匹配时跳过该候选。遇到链接、权限错误或读取期间身份变化时，停止补件并报错。
普通文件首次从本地来源补齐报告 `imported`，从原始上游下载补齐报告 `downloaded`。已有文件核验通过、组件 OCI 准备成功，或从私有分发取回整组并核验成功，报告 `ready`。

`publish` 向已绑定的私有仓库分发。准备或发布期间，每个 ORAS 操作默认限时 300 秒，可用 `--transfer-timeout SECONDS` 调整。
ORAS 读取 blob 或 manifest 描述符，或将 manifest 内容写到标准输出时，只有工具明确报告当前 HTTPS 请求遇到 EOF 才重试一次，两次共用这段时间。
超时会终止工具并报告传输失败，已完整核验的成员可供下次复用。认证、缺件、文件输出和写操作均直接返回各自结果。GitHub API 错误直接返回。

普通文件组的 blob 上传、逐摘要接收和产品发布的 blob 描述符核验各最多四项同时执行。首个错误停止分派新成员，等在途操作结束后返回该错误。
普通组先上传文件和 config，再提交 manifest。发布核验先核对所有 manifest 和成员尺寸，再检查按摘要去重的 config 和 layer 描述符，最后核对产品标签。

#### 发布身份与内容复用

源锁和发布策略留在 Git。发布者从干净的完整源码提交 S 准备制品，产品版本读取
`release/current.json`；`v<release_version>` tag、产品 Release、发行包附件名和产品 Package 标签共用该身份。
发布器先冻结完整输入及草稿意图，再上传并回读 GHCR 内容和附件，最后确认正式发行。
同次草稿资源准备中，普通文件组和原生 OCI 镜像的成功 blob 检查只绑定当前 ORAS 客户端、registry、
完整摘要与精确大小；跨组可复用，失败不记入。发布前、正式发布后及下一次命令分别建立新检查范围，
重新核对 blob、manifest、产品标签与仓库/Package 可见性，避免准备后的删除或撤权被旧结果掩盖。
检查结果不写入持久缓存；成员按锁定的 OCI 资源身份和内容格式分发。

Release 附件逐次核对实际对象 ID、成员集合、上传状态、大小和意图 label；内容核验优先采用
[GitHub Release assets API](https://docs.github.com/en/rest/releases/assets#list-release-assets) 的服务端
`digest=sha256:<固定摘要>`，避免重新下载已经由服务端证明相同的包。缺失或 `null` 摘要仍完整读取正文并计算
SHA-256；非空但格式、算法或值不符直接报冲突，不回退掩盖矛盾。label 是发布者提供的意图标识，不能替代
服务端摘要。最后一次成员回读也比较 digest，拒绝同名附件替换、摘要变化或撤回；正式发行重试仍只读核验。
`index.json` 由原锁、标准包描述与实际 manifest 派生，记录内容身份；分发 digest 不回写 S，避免提交
依赖自身产物。可分发验证摘要独立声明实际验证范围，不作为每次发布重跑整套测试的前提。
同一正式产品版本只对应一次固定的完整发布组合。已发布的同字节组合可完整回核复用，不能追加或覆盖
用途、输入或附件；中断草稿只补齐原意图中的缺件。后续改变正式组合须更新产品版本并形成新的干净、
已推送提交 S，再按完整集合发布。普通依赖文件继续按原摘要复用；两个项目镜像及其完整构建上下文
必须重新对应新 S，不能把旧镜像重新标记为新提交。
普通文件组把每份原文件直接作为 OCI blob 层，不重新打包整组 tar；一个 wheel 或小型 index 文件变化只需
传输新内容及其映射，未变层按实际摘要复用。传输 manifest 只描述组内路径、原文件层摘要、大小与执行属性，
接收端仍从当前原锁和原快照核验完整成员与资格；OCI 层的 SHA-256 不替代 npm 原锁的 SHA-512 等原摘要算法。
需要从快照展开的组先进入独占暂存，原锁与全部成员验证通过后才发布，不能按远端映射自行认定平台或许可。
源码消费默认选择自身发布身份声明的产品 Release，也可用 `--release` 显式选定规范产品标签。
所选用途的语义输入不匹配就失败，不继续试更旧标签。
项目镜像的构建提交必须与所选源码或标准包固定提交一致，不能按依赖复用规则放宽。源码消费核验原完整
构建 context；标准包按已绑定产品索引的 manifest 摘要消费同一原件。资产发布不能代替构建、评测或运行验收。

普通手工 CI 从当前锁和 Actions 缓存准备验证依赖，流程见[GitHub Actions](#github-actions-与提交身份)。
显式私有分发所消费的发行须覆盖所选平台、用途及其声明依赖；未变化的原件和远端 blob 按摘要
复用。发布验证依赖资产无需构建知识库项目镜像或准备模型，未包含的用途需另选相符发行并核验当前输入。

#### 仓库权限与凭据

源码消费和发布默认从当前检出的 GitHub `origin` 取得私有仓库身份，GHCR 为同仓库关联的
`ghcr.io/<owner>/<name>-assets`；`--repository owner/name` 必须匹配 `origin`，并同时选择关联的
Release 与包仓库，不配置第二个独立托管目标。`origin` 是仓库外的受控发布配置；缺失或非 GitHub 地址时，
源码在线分发和发布失败。标准包从已绑定的产品索引读取仓库身份；可用 `--repository` 明确核对该身份，
不查询 Git `origin`。读取需仓库访问与 `read:packages`，发布还需
`write:packages`。凭据来自本机 `gh`/Git credential 或受控环境 token，不放入命令参数、索引或 Git。
使用 `gh` 时可在准备前运行 `gh auth refresh --hostname github.com --scopes read:packages`；
发布者额外申请 `write:packages`。仓库与包都必须保持 private；授权或计费条件不满足时停止，不能转公开。
初次从选定 Release 取得锁定 ORAS 原包并校验 SHA，随后才使用它获取其余制品。

#### 本地资产布局与资料资格

Linux 默认资产根是 `/var/lib/lyraflock-offline-assets`，Windows 是
`%LOCALAPPDATA%/lyraflock/offline-assets`；`--asset-root` 可选择明确的本机根。Linux 本地镜像 registry
使用 `/var/lib/lyraflock-offline-registry`。资产路径按平台与用途分隔：

```text
linux/amd64/toolchain/<tool>/<input-id>
windows/amd64/toolchain/<tool>/<input-id>
<platform>/backend/<kind>/<input-id>
<platform>/knowledge-base/<component>/<input-id>
<platform>/frontend/<module>/<input-id>
shared/noarch/models/<model>/<input-id>
shared/noarch/datasets/<dataset>/<snapshot-id>
shared/noarch/signatures/clamav/<member>/<input-id>
.staging/<run-ref>
```

组内每个文件都占有独立路径，文件名也不能同时用作子目录名。Windows 和共享组按大小写不敏感的规则核对路径，
每级名称均须符合 Windows 文件名规则，包括保留名称、字符及结尾空格或点的限制。

同一模型或数据原件只保留在共享层。生成模型明确排除，不迁移或上传。任务模型配置由知识查询安装器从
当前应用 Settings 和 provider 编译器投影至原运行的 `config/lyraflock-kb/task-model-provider.json`。资料读取映射
由同一安装器写入逻辑路径 `/etc/lyraflock-kb/query-reader-mounts.json` 经实例资源映射得到的宿主位置。
这两份文件属于安装配置，不进入共享资产树；模型凭据单独按受管 Secret 交付。配置与映射的职责见[查询安装边界](../docs/knowledge_base/contract/specifications/delivery_and_operations.md#isolated-integration-deployment)。
PC 资料只有原来源、许可、版本、原始字节、资格与冻结划分全部成立时才可分发；候选或未合格资料保持缺件，
不因为公开 URL、格式副本或达到样本数量就获得分发或评测资格。
供应链中的资料清单摘要代表维护者已逐份完成分发许可复核并冻结的集合；物化器核对这份批准快照及其全部
原件字节，不自行作法律判断，也不把准备状态当作业务采用或评测资格。许可或原件变化须重新审核并冻结新摘要。

#### 知识库组件与构建输入

运行 `python -B -m scripts.assets prepare --module knowledge-base/clamav-signatures`，按[供应链锁](../release/supply-chain.lock.json)准备 ClamAV 特征库。默认只使用本地文件。缺件时，按来源选择一个联网选项。

- `--online` 从选定的私有 Release 补齐已发布的锁定版本。
- `--allow-download` 从锁中指定的官方地址下载。官方地址可能已提供更新版本。下载内容与锁定摘要不符时，准备失败。需要旧版本时，请查找与锁匹配的本地文件或已发布资产。

`main.cvd`、`daily.cvd` 和 `bytecode.cvd` 分别存放，每份原件都保留内嵌的 `COPYING`。只更新 `daily.cvd` 时，其他两份文件可以继续复用。维护者应先验证新原件的官方签名，核对文件头中的版本和构建时间，再按[更新说明](../release/README.md)修订锁定记录。

[安装预检](../deploy/knowledge_base/install_tasks.py)核对三份原件的文件名、大小和 SHA-256。[正式安装](../deploy/knowledge_base/scan_engines.py)还会在锁定的镜像中运行 `sigtool` 验签。

[宿主](../src/knowledge_base/adapters/execution/content_task_broker_host.py)从 `daily.cvd` 的文件头读取构建时间。[扫描服务](../src/knowledge_base/workers/content_task_broker_once.py)不按库龄拒绝扫描，但构建时间不能晚于数据库记录的本次扫描时间。[结果校验](../src/knowledge_base/adapters/execution/content_task_broker.py)还会检查扫描证明的到期时间与扫描时间之差是否等于规定的有效期。

可用重复的 `--source-asset-root` 读取已有同布局根，或用
`--source-group backend/development=/absolute/existing/wheelhouse` 指向该用途的既有原件池。
自动复用旧组仅检查当前平台、当前模块下名称为完整 64 位十六进制输入标识的目录，不读取旧 manifest 作为资格。
按当前所需相对路径和摘要检查普通文件，匹配才复制；同名旧内容不符时继续寻找当前缺件，不能使用旧版本代替。
当前目标、显式来源及摘要命名叶的错误字节仍直接报错，不被这项旧组候选规则放行。
既有相同内容按真实摘要复用，不重下大型模型；只有缺失对象才进入准备。整组 Release 选择仍要求当前语义输入
完全一致，本地单文件复用不触发更早发布回退，也不继承旧许可或验证结论。构建器继续核验所选原件与
`build-input-manifest.json`。OCI 需要完整的 index、平台 manifest、config 和全部 blob。
manifest 保留层的应用顺序及重复引用，准备与最终回读都按唯一的层文件处理。
`ready` 表示文件身份成立，镜像加载状态由 Docker daemon 单独确认。
OCI 准备还可重复传入 `--source-blob-root` 指向已有 SHA-256 内容根，只按所需摘要读取平铺叶或
registry 的 `<前两位>/<完整摘要>/data`，不扫描整个 Docker 存储。只有明确 `--allow-download` 才从
原锁仓库以匿名 ORAS 补齐缺件。传输失败的处理见[联网权限与传输预算](#联网权限与传输预算)。

同一次规划中，Docling、运行组件、构建组件和模型共用一份经发行版本及摘要清单核对的候选锁。
`knowledge-base/build-components` 单独准备 Linux 项目服务与解析工作器的基础镜像，以及原构建输入
登记的 Restic 运行工具。同一基础镜像引用只准备一份；版本、摘要和运行工具选择都来自既有构建输入解析器，
不另设工具或镜像版本。它与运行组件按各自用途选择，生成项目上下文无需准备全部知识库运行组件。

`backend/system-packages` 与 `knowledge-base/system-packages` 从 `deploy/system-packages.lock.json`
分别选择 Alpine、Debian 官方系统包原件和固定 pip wheel。Alpine 将逐项验真的 `.apk` 直接交给
`apk` 验签、解析依赖并安装，无需仓库索引；Debian 同时保留官方签名索引，供断网升级解析完整依赖闭包。
基础镜像保留 Python 3.12.10，构建时在断网阶段升级系统包并核对解释器摘要不变；缺件、摘要或签名不符
会终止构建。Alpine 稳定分支会替换旧包。维护候选锁时按同一份官方签名索引更新包及其精确版本依赖，
并用锁定的基础镜像验证断网安装。复建历史提交时可从留存的资产根导入原件。联网维护使用
`--allow-download` 补齐仍在上游的锁定字节，Debian 历史固定索引从同一提交的完整资产发行获取。知识库上下文生成器必须通过 `--system-package-root` 接收当前 Debian 组目录，全部原件加入
既有上下文摘要。

```powershell
python -B -m scripts.assets prepare --platform linux/amd64 --module knowledge-base/build-components --online
python -B -m scripts.assets status --platform linux/amd64 --module knowledge-base/build-components
```

离线准备省略 `--online`。`generate_import_image_build_context` 入口的 `--component-oci-root`
指向上述 `status` 返回的组目录，项目上下文核验也使用同一组。若原锁直接固定平台 manifest，准备结果只
生成引用该摘要的本地定位 index；它不是上游原 index，也不产生新的源锁。原 manifest、config 和全部
layer 字节及原有层顺序保持不变。已有项目镜像的模块选择不会自动加入构建基础镜像，构建所需原件由准备
上下文的步骤明确选择。

`knowledge-base/project-service` 与 `knowledge-base/docling-worker` 分别共享原生项目镜像，
准备、发布和接收均通过 `--build-context` 指向 `generate_import_image_build_context` 生成的完整上下文。
入口重算当前干净提交、工具、依赖、模型及构建清单身份；缺少上下文时明确报缺件，
不靠镜像标签自行认定匹配。
上下文本身不进入制品，接收者从共享依赖和模型重组；OCI 复制保留原 manifest 与 layer 摘要，
避免源码迭代时重新打包未变化的大层。`--source-group <镜像模块>=<原 OCI layout>` 可导入已有原件。

`backend/gateway-build` 是 Caddy 的原生 Go 文件代理快照，包含原 `go.mod`、`go.sum` 和模块代理缓存，
由供应链中的 Caddy 版本、编译镜像、快照摘要和项目 `deploy/gateway/go.mod/go.sum` 共同绑定。维护者用
`--source-group backend/gateway-build=<快照目录>` 导入已有快照；构建器直接只读挂载准备结果，
用 Go 原生依赖解析和官方 sumdb 公钥校验本地缓存，编译缓存仍归原 BuildKit 所有。
构建使用已认证模块原件中的官方入口和项目 Go 锁；快照内 `source/go.mod/go.sum` 保留上游来源证据。
临时消费模块核对锁定 Caddy 版本，并以 `-mod=readonly` 编译该入口，使 Caddy 能从依赖信息识别真实版本。
快照不含可变锁文件、编译缓存或运行状态；更新依赖时只重新准备发生变化的输入。

`backend/components` 保存基础镜像的原锁 OCI 闭包。正式构建逐件验证 index、平台 manifest、config
和全部层，以本地 OCI context 绑定原不可变镜像引用；缺件在构建前拒绝，不回退到 Registry 拉取。

`exec` 提供锁定版本工具、按用途映射的原生 npm 缓存及 Python wheel 根。
npm 启动脚本固定使用已选 Node 的绝对路径；复用时核对完整字节、普通单链接文件和 POSIX `0755`
执行模式，内容或权限不符时停止，不改写既有入口。
本地准出与 CI 共用 `common/backend_dependencies.ps1`：从原用途选择导出带摘要的依赖，
一次同步外部依赖后离线安装项目。工作台的前端依赖在前端验证阶段准备。
新虚拟环境使用资产环境中解析得到的 Python 精确路径，并先核对原发布版本。
后续校验消费已准备环境；缺件返回准备阶段，不在测试中下载或安装系统依赖。
`backend/build` 及其构建后端按 Alpine 基础镜像选择 musl wheel，知识库导入构建使用 glibc 容器的 ABI，
Linux 宿主开发依赖按宿主平台选择。在同一目标上，每个包名的有效依赖必须指向同一条锁记录。
多条依赖可以合并该记录的 extras，同版本的不同来源同时生效时规划会报告歧义。
项目根依赖在基础环境及已选 extras 中求值，各可选组使用本组的 extra。extra 和开发组名忽略大小写，
连续的连字符、下划线和点视为一个连字符。开发组展开 `include-group` 引用后按空 extra 求值。
离线目标提供操作系统、架构和解释器信息。依赖条件若要求具体的系统发行号或版本号，规划会报告该条件无法判定。
工具归档允许在平台之后指定 ABI，组目录由实际消费者决定。

路径或挂载变化必须重新验证实际 UID、ACL、只读挂载和安装绑定；摘要相同不能复用已经失效的路径证明。
整组目录重命名迁移也须在停止消费者后，由原所有者核对运行消费者已停止及目录身份，不能带到新根后沿用。
ClamAV 固定库身份及扫描证明时效、实时授权、构建身份与评测结论仍由各自消费者验证。
验证报告、语料和模型不进入 Git，暂存清理只针对本次
拥有的路径，持久资产不会随验证结束被清空。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[assets/](assets)**
  - [\_\_init\_\_.py](assets/__init__.py) — 按平台和模块准备、共享及消费现有锁定制品；不初始化业务或记录测试结论。
  - [\_\_main\_\_.py](assets/__main__.py) — 统一离线资产 CLI；显式准备、执行与发布，初始分派只依赖 Python 标准库。
  - [catalog.toml](assets/catalog.toml) — 仅声明已支持的平台与模块用途；版本、文件成员和摘要仍读取各自原锁。
  - [dependency\_inputs.py](assets/dependency_inputs.py) — 核验原锁选出的 OCI、Python wheel 与源码工具缓存，作为宿主构建输入，不安装或联网。
  - [distribution.py](assets/distribution.py) — 以产品 Release 索引绑定源码和制品，以固定摘要消费资源；网络仅由显式操作启用。
  - [download.py](assets/download.py) — 仅为离线资产准备补齐锁定 HTTPS 文件；不提供运行时网络客户端。
  - [files.py](assets/files.py) — 按已规划的文件身份复用或补齐资产；不解析业务锁、不安装运行环境。
  - [go\_modules.py](assets/go_modules.py) — 按原 Caddy 版本和构建镜像物化准备态 Go 模块缓存，不下载或推断构建已通过。
  - [groups.py](assets/groups.py) — 离线资产的文件、锁引用、资产组和发布清单，以及不可变输入身份的计算。
  - [locked\_inputs.py](assets/locked_inputs.py) — 解释现有发布锁的选中输入；标准库导入不要求项目环境或第三方解析器。
  - [materialization.py](assets/materialization.py) — 按模块声明展开资产组，核对资料快照、Go 缓存及原生 OCI 的清单和文件。
  - [oci\_components.py](assets/oci_components.py) — 从原锁解释 OCI 组件来源、平台和唯一物理文件，回读本地布局与层内容。
  - [oci\_prepare.py](assets/oci_prepare.py) — 按原锁准备 OCI 原始字节；复用精确本地来源，显式联网时才以匿名 ORAS 补齐缺件。
  - [package\_inputs.py](assets/package_inputs.py) — 核对固定产品索引与标准包需求；只消费已选材料，不查询 Git、网络或执行宿主工具。
  - [planning.py](assets/planning.py) — 按平台和模块投影原锁输入；规划只读，不下载、不安装、不创建运行目录。
  - [project\_image\_inputs.py](assets/project_image_inputs.py) — 从干净源码提交、候选构建锁与模块声明派生项目镜像输入组。
  - [project\_images.py](assets/project_images.py) — 核验项目原生 OCI 的源码 context 或已发行的固定摘要；不构建或重打包镜像层。
  - [publication.py](assets/publication.py) — 按同一产品身份冻结发行成员，以远端完整回读确认发布和恢复结果。
  - [runtime.py](assets/runtime.py) — 把已准备的原生工具和缓存限定到一个子进程；不安装业务、不改宿主 PATH。
  - [system\_packages.py](assets/system_packages.py) — 将系统包原件投影到既有离线资产组，供镜像构建消费同一冻结闭包。
- **[common/](common)**
  - [\_\_init\_\_.py](common/__init__.py) — 集中稳定输入、仓库视图、安全输出、文档生命周期、运行身份与验证目标辅助。
  - [backend\_dependencies.ps1](common/backend_dependencies.ps1) — 为本地准出和 CI 提供同一冻结后端依赖准备过程。
  - [candidate\_wheel.py](common/candidate_wheel.py) — 以标准库读取构建 manifest 选定的 wheel，核验制品成员、身份与安装字节。
  - [ci\_evidence\_limits.py](common/ci_evidence_limits.py) — 共享 CI 中间证据输入预算；最终上传报告另按其发布预算约束。
  - [cli\_arguments.py](common/cli_arguments.py) — 为运维脚本提供中文帮助和不回显输入值的参数错误提示。
  - [console.py](common/console.py) — 工程脚本控制台输出工具。
  - [deployment\_package.py](common/deployment_package.py) — 标准离线包的只读成员、内容与镜像归档核验；不构建或发布制品。
  - [descriptor\_io.py](common/descriptor_io.py) — 向调用方持有的文件描述符完整写入字节。
  - [file\_identity.py](common/file_identity.py) — 判定文件系统路径是否为符号链接、junction 或 Windows reparse point。
  - [frontend-validation-paths.d.mts](common/frontend-validation-paths.d.mts) — 前端验证输出解析器的静态调用合同。
  - [frontend-validation-paths.mjs](common/frontend-validation-paths.mjs) — 为前端验证派生仓库外、按项目隔离的构建与 Vite 缓存路径。
  - [frontend\_artifact.py](common/frontend_artifact.py) — 核验工作台独立构建的静态文件闭包；安装过程不调用 npm。
  - [generated\_documents.py](common/generated_documents.py) — 集中声明发布清单及其生成器完整或部分拥有的仓库相对路径。
  - [generated\_regions.py](common/generated_regions.py) — 解析并改写 Markdown 中由生成器部分拥有的唯一行级区域。
  - [install\_arguments.py](common/install_arguments.py) — 解析知识服务与工作台安装参数，核对组合安装和静态预检条件。
  - [install\_candidate.py](common/install_candidate.py) — 标准库候选安装协调：核验候选、离线安装，再由新解释器加载业务安装器。
  - [install\_source\_identity.py](common/install_source_identity.py) — 固定 Git 来源、核验控制材料，并按安装布局投影 wheel 与角色源码身份。
  - [instance\_management.py](common/instance_management.py) — 把源码入口绑定到本机已安装的管理程序，安装与更新共用既有验证流程。
  - [invoke\_frontend\_validation.ps1](common/invoke_frontend_validation.ps1) — 由独立锁持有进程执行业务页面验证，使调用父进程异常退出时锁仍覆盖存活的 Node 子树。
  - [junit\_evidence.py](common/junit_evidence.py) — 从稳定文件或字节快照解析被动 JUnit，并交付不可变 testcase 证据。
  - [mypy\_validation\_cache.ps1](common/mypy_validation_cache.ps1) — 管理本地 mypy 增量缓存的独占使用与环境轮换。
  - [native\_configuration.py](common/native_configuration.py) — 核验原生工作台的冻结分片，按服务账户发布环境文件、插件声明和模型目录。
  - [npm\_validation.ps1](common/npm_validation.ps1) — 为全部受支持前端验证入口提供 npm 环境默认拒绝、唯一固定命令配置与依赖树跨进程 lease。
  - [python\_dynamic\_loading.py](common/python_dynamic_loading.py) — 登记静态治理无法闭合的 Python 规范动态加载入口。
  - [python\_layout.py](common/python_layout.py) — 仓库 Python 包布局、构建投影与源码维护命令。
  - [readme\_lifecycle.py](common/readme_lifecycle.py) — 解析 README 首行声明的通用文档生命周期元数据。
  - [release\_identity.py](common/release_identity.py) — 严格解析发布身份清单，并提供跨治理消费者共享的不可变身份模型。
  - [repository\_files.py](common/repository_files.py) — 仓库候选文件发现与文本类型判定。
  - [repository\_layout.py](common/repository_layout.py) — 仓库根与本地运行产物路径的单一治理契约。
  - [repository\_outputs.py](common/repository_outputs.py) — 安全读取并以可恢复事务发布仓库内生成器输出。
  - [responsibility\_text.py](common/responsibility_text.py) — 从 Python 模块说明、Markdown 开篇和源码头注释提取仓库导航使用的职责文字。
  - [source\_archive.py](common/source_archive.py) — 离线源码包身份。包外的发行摘要是信任起点，包内清单用于发现解压后的增删和漂移。
  - [source\_urls.py](common/source_urls.py) — 解析锁文件和来源说明中无凭据的 HTTPS 地址。
  - [stable\_file\_input.py](common/stable_file_input.py) — 以唯一受控句柄打开或消费有界普通文件。
  - [systemd\_properties.py](common/systemd_properties.py) — 读取宿主命令返回的具名属性，供安装、备份和维护入口共用。
  - [test\_resource\_evidence.py](common/test_resource_evidence.py) — 核对数据库与独占集群测试的分类和执行闭包。
  - [text\_identity.py](common/text_identity.py) — 提供 Markdown 物理行切分和可见字符安全检查。
  - [validation\_environment.ps1](common/validation_environment.ps1) — 管理仓库验证的执行环境、固定工具链探测与受控命令运行。
  - [validation\_evidence.ps1](common/validation_evidence.ps1) — 校验与独占创建仓库外证据目录，绑定前端报告路径及 JUnit 核验命令。
  - [validation\_summary.ps1](common/validation_summary.ps1) — 记录本地验证的源码身份、准备阶段和检查结果，写入证据目录的 JSON 摘要。
  - [validation\_targets.py](common/validation_targets.py) — 从仓库布局与 Git 候选派生类型、覆盖率和网络检查目标。
- **[contracts/](contracts)**
  - [\_\_init\_\_.py](contracts/__init__.py) — 导出运行时契约快照。
  - [export\_contracts.py](contracts/export_contracts.py) — 导出可独立消费的契约快照。
  - [sync\_business\_workbench\_openapi.py](contracts/sync_business_workbench_openapi.py) — 从工作台路由同步同源接口的 OpenAPI 文档。
  - [verify\_workbench.py](contracts/verify_workbench.py) — 核对工作台同源 API、权限映射和平台数据契约。
- **[docs/](docs)**
  - **[knowledge\_base/](docs/knowledge_base/README.md)** — 知识库合同治理脚本
  - [\_\_init\_\_.py](docs/__init__.py) — 提供配置/Operator 参考、README 物理职责投影和手写 Markdown 链接校验入口。
  - [check\_document\_links.py](docs/check_document_links.py) — 检查仓库 Markdown 的本地文件、目录、标题锚点和源码行号链接。
  - [markdown\_text.py](docs/markdown_text.py) — 从 Markdown 语法节点提取可见文字、标题层级和文档内唯一的章节锚点。
  - [repository\_responsibility\_contract.py](docs/repository_responsibility_contract.py) — 声明 README 仓库职责导航 v2 的唯一部分生成区身份。
  - [repository\_responsibility\_sources.py](docs/repository_responsibility_sources.py) — 从文件自身或受控机器合同提取仓库职责导航使用的单行摘要。
  - [sync\_configuration\_reference.py](docs/sync_configuration_reference.py) — 从 Settings 元数据与部署静态合同生成应用运行配置完整参考。
  - [sync\_database\_descriptions.py](docs/sync_database_descriptions.py) — 从结构所有者的唯一说明资源生成数据库参考文档，不连接现场或维护第二份对象语义。
  - [sync\_operator\_cli\_reference.py](docs/sync_operator_cli_reference.py) — 从唯一 `COMMAND_DESCRIPTIONS` catalog 生成或检查 Operator CLI 命令参考。
  - [sync\_repository\_responsibilities.py](docs/sync_repository_responsibilities.py) — 生成或检查 README 中按物理导航边界分区的仓库职责投影。
- **[governance/](governance)**
  - **[policies/](governance/policies)**
    - [public\_surface\_policy.json](governance/policies/public_surface_policy.json) — 声明网关允许代理和禁止暴露的 HTTP 路径前缀，供公开面治理检查与发布输入摘要共同消费。
  - [\_\_init\_\_.py](governance/__init__.py) — 项目静态策略、公开面、源码说明与敏感内容的只读检查入口。
  - [check\_caddy\_adapted\_config.py](governance/check_caddy_adapted_config.py) — 校验正式 Caddy `adapt` 输出的工作台单入口安全语义。
  - [check\_coverage\_report.py](governance/check_coverage_report.py) — 读取 coverage JSON，校验生产文件闭集与行、分支计数。
  - [check\_network\_client\_boundary.py](governance/check_network_client_boundary.py) — 以代码级能力闭包约束统一安全出站边界。
  - [check\_public\_surface.py](governance/check_public_surface.py) — 校验公开面意图策略与后端实际路由闭包。
  - [check\_sensitive\_content.py](governance/check_sensitive_content.py) — 只扫描高置信凭据，不把 URL、IP、路径或业务上下文误判为 Secret。
  - [check\_type\_escape\_policy.py](governance/check_type_escape_policy.py) — 阻断生产类型逃逸与检查关闭，并要求测试 ignore 标明精确错误码。
  - [ci\_evidence\_checkpoint.py](governance/ci_evidence_checkpoint.py) — CI 完整验证报告的有界传递、来源核对与现场信息过滤。
  - [prepare\_ci\_reports.py](governance/prepare_ci_reports.py) — 核对本轮验证证据，只把受控计数与身份投影为可分发产品摘要。
  - [public\_surface\_policy.py](governance/public_surface_policy.py) — Caddy 反代前缀与禁止公开前缀策略的无框架严格加载边界。
- **[knowledge\_base/](knowledge_base)**
  - **[evaluation/](knowledge_base/evaluation)**
    - [run\_version\_evaluation.py](knowledge_base/evaluation/run_version_evaluation.py) — 知识校准与版本评测的隔离执行入口；宿主核实际 stdin 进程后交付固定用途和最小描述。
  - [\_build\_input\_primitives.py](knowledge_base/_build_input_primitives.py) — 提供知识库镜像构建输入共用的确定性身份与文件边界原语。
  - [generate\_business\_samples.py](knowledge_base/generate_business_samples.py) — 在全新仓库外目录生成固定字节的 PDF、DOCX、XLSX 合成资料及验收事实清单。
  - [generate\_import\_image\_build\_context.py](knowledge_base/generate_import_image_build_context.py) — 在调用方指定根生成或复核复用两个受 binding 管理镜像的确定性构建上下文。
  - [generate\_import\_image\_build\_verification\_records.py](knowledge_base/generate_import_image_build_verification_records.py) — 核验构建清单、OCI layout、Docker inspect 与解析器运行结果并生成镜像记录。
  - [import\_timings.py](knowledge_base/import_timings.py) — 在工作台宿主只读统计上传到预览、发布确认到活动版本核验的耗时。
  - [import\_worker\_image\_build\_inputs.py](knowledge_base/import_worker_image_build_inputs.py) — 从冻结候选读取项目镜像、解析镜像与恶意文件扫描器的真实 owner。
  - [internal\_development\_calibration\_cases.json](knowledge_base/internal_development_calibration_cases.json) — 声明内部校准六题的合成来源、原文事实与两阶段预期，供样本生成和结果核对共用。
  - [project\_runtime\_tools.py](knowledge_base/project_runtime_tools.py) — 从已锁定 Restic OCI 离线导出项目任务所需的最小 ELF 文件闭包。
- **[operations/](operations)**
  - **[container/](operations/container)**
    - [\_\_init\_\_.py](operations/container/__init__.py) — CI 角色镜像构建与证据检查的实现包；本文件不重导出实现。
    - [ci\_evidence.py](operations/container/ci_evidence.py) — 构建真实角色镜像，并校验 image inspect 身份与 operations 离线边界。
    - [install\_buildx.py](operations/container/install_buildx.py) — 从当前离线锁安装原版项目 Buildx，并显式建立调用身份的私有客户端。
  - **[edge\_security/](operations/edge_security)**
    - [\_\_init\_\_.py](operations/edge_security/__init__.py) — 提供 TLS、宿主入站 ACL、容器出站 PMTU 修正与 systemd 网关生命周期入口。
    - [\_docker\_socket\_peer.py](operations/edge_security/_docker_socket_peer.py) — 通过本机已登记的 Docker Unix socket 读取监听进程的内核身份。
    - [compose\_runtime.py](operations/edge_security/compose_runtime.py) — 核对冻结的 Compose 入口身份，并在宿主 MSS 保护下启动或停止公开容器。
    - [engine\_control.py](operations/edge_security/engine_control.py) — 核对已登记的本地 Docker 端点、守护进程及其所属 systemd 服务。
    - [install.py](operations/edge_security/install.py) — 从版本化边缘策略预验证、原子安装并核验宿主运行材料。
    - [local\_bind.py](operations/edge_security/local_bind.py) — 以最小 socket 能力核对边缘端点或本机工作台端口的绑定。
    - [pki.py](operations/edge_security/pki.py) — 按边缘策略创建离线根 CA、签发服务器 CSR 并验证生产证书链。
    - [runtime.py](operations/edge_security/runtime.py) — 在生产宿主上执行失败关闭的 Docker 前置 ACL 与网关生命周期。
  - **[runtime/](operations/runtime)**
    - [\_\_init\_\_.py](operations/runtime/__init__.py) — 运维运行时配置、拓扑、卷与部署预检的私有实现包。
    - [application\_postgres.py](operations/runtime/application_postgres.py) — 宿主安装的 PostgreSQL 身份文件发布、集群创建与容量核验，共享角色规划入口。
    - [application\_postgres\_assets.py](operations/runtime/application_postgres_assets.py) — 安装器单向渲染应用 PG 的私密资源登记；不连接数据库、不启动或接管既有容器。
    - [application\_postgres\_capacity.py](operations/runtime/application_postgres_capacity.py) — 从显式登记的 PGDATA 卷采集容量；固定实例 timer 不接受请求方选择路径或 SQL。
    - [application\_postgres\_install.py](operations/runtime/application_postgres_install.py) — 首次安装的显式 PG 消费者：登记新资源、启动专属集群并创建职责角色，不接管既有对象。
    - [application\_postgres\_roles.py](operations/runtime/application_postgres_roles.py) — 从统一职责合同生成新集群的登录角色和授权语句，不依赖宿主工具或 Docker。
    - [backend\_maintenance\_probe.py](operations/runtime/backend_maintenance_probe.py) — 在应用网络命名空间内检查存活、构建身份和业务就绪状态。
    - [backend\_runtime\_source.py](operations/runtime/backend_runtime_source.py) — 按运行入口的 Python import 闭包生成角色镜像所需的最小 `scripts` 源码树。
    - [compose\_contract.py](operations/runtime/compose_contract.py) — 当前单实例 Compose 渲染结果、Secret 拓扑与部署输入合同。
    - [config\_preflight.py](operations/runtime/config_preflight.py) — 读取 deploy env、Compose JSON、实例根和发布参数，复用唯一 Settings 与上游注册表执行只读、失败关闭的 Linux 单实例启动准入预检。
    - [deployment\_environment\_contract.py](operations/runtime/deployment_environment_contract.py) — Linux Compose 部署环境文件与宿主 Secret 权限输入合同。
    - [deployment\_self\_check.py](operations/runtime/deployment_self_check.py) — 在后端镜像内对显式候选 PG 执行部署自检，不读取活动应用绑定。
    - [model\_configuration.py](operations/runtime/model_configuration.py) — 为受管命令启动实例模型管理。
    - [network\_show.py](operations/runtime/network_show.py) — 已绑定实例内的只读网络投影；不启动应用、连接上游或写入运行目录。
    - [plugin\_management.py](operations/runtime/plugin_management.py) — 选中实例内部的插件控制客户端；通过私有端点读取策略、提交配置修订及查询生命周期回执。
    - [tls\_edge\_probe.py](operations/runtime/tls_edge_probe.py) — 按证书身份验证 TLS、限制未登记来源并直接检查后端的未登录响应。
    - [tls\_material\_status.py](operations/runtime/tls_material_status.py) — 在一次性 backend 容器中验证叶证书有效期、私钥匹配和公共 IPv4 身份。
    - [tool\_management.py](operations/runtime/tool_management.py) — 在当前软件执行环境中只读编译工具目录或核验实际实例样本；不启动业务资源。
    - [volume\_layout.py](operations/runtime/volume_layout.py) — 校验并初始化中立目录契约声明的 Linux 单实例宿主布局。
  - **[storage\_generation/](operations/storage_generation/README.md)** — PostgreSQL 存储代次控制
  - **[workbench/](operations/workbench)**
    - [\_\_init\_\_.py](operations/workbench/__init__.py) — 为 Linux 标准包生成并管理独立工作台实例。
    - [cli.py](operations/workbench/cli.py) — 单机工作台的 lyfk instance 操作。
    - [database.py](operations/workbench/database.py) — 在当前实例的空数据库中安装工作台结构、分权凭据和首位管理员。
    - [entry.py](operations/workbench/entry.py) — Linux 标准包入口。隔离解释器不加载用户站点、当前目录或 .pth 文件。
    - [files.py](operations/workbench/files.py) — 原生和容器单机安装共用的包位置、规范路径与独占文件写入。
    - [initial\_access.py](operations/workbench/initial_access.py) — 原生单机与容器单机共用的管理员口令输入和独立服务端证书。
    - [instance.py](operations/workbench/instance.py) — 单机标准包的实例身份。所有内部路径和职责由一个受管目录派生。
    - [models.py](operations/workbench/models.py) — 原生工作台的模型参数解析、凭据校验、登记预检和配置落盘。
    - [pg\_offline.py](operations/workbench/pg_offline.py) — 原生与容器单机工作台共用的离线 PostgreSQL 检查，不创建或启动集群。
    - [recovery.py](operations/workbench/recovery.py) — 单机同构建冷备份。停写后完整归档，先在私有目录验证再发布到空目标。
    - [server.py](operations/workbench/server.py) — 由标准包的低权限 Web 单元进入正式装配。进程只持有本角色凭据。
    - [services.py](operations/workbench/services.py) — 用 systemd 的进程组、私有挂载和低权限身份管理单机实例。
    - [setup.py](operations/workbench/setup.py) — 首次安装预检、站点证书和默认本机工作台。
  - **[workbench\_compose/](operations/workbench_compose)**
    - [\_\_init\_\_.py](operations/workbench_compose/__init__.py) — 无宿主控制器的工作台单机容器安装。
    - [cluster.py](operations/workbench_compose/cluster.py) — 单机容器独立集群的首次登记、分权及中断对账。只接受既有安装器生成的角色计划。
    - [database.py](operations/workbench_compose/database.py) — 由单机安装作业持独占锁发布工作台数据库；完成后只核验，绝不重建管理员或重写数据。
    - [guard.sh](operations/workbench_compose/guard.sh) — 单机数据库入口。每次启动都核实卷绑定，数据库停止前一直持有进程锁。
    - [maintenance.py](operations/workbench_compose/maintenance.py) — 单机状态与离线站点变更。两把进程锁覆盖校验和落盘，未提交时两个服务均拒绝启动。
    - [model.py](operations/workbench_compose/model.py) — 单机容器的首次模型授权。只连接同实例数据库，外部验证由低权限 Web 在启动时执行。
    - [recovery.py](operations/workbench_compose/recovery.py) — 断网停机备份与同构建空卷恢复。原卷必须仍能证明当前数据和两本治理账本没有推进。
    - [setup.py](operations/workbench_compose/setup.py) — 在命名卷中初始化单机工作台。已完成安装只做一致性复核，不重置原凭据。
    - [volume\_snapshot.py](operations/workbench_compose/volume_snapshot.py) — 单机维护作业的权限校验和空卷写入。归档不能指定恢复时的属主或权限。
    - [volumes.py](operations/workbench_compose/volumes.py) — 单机安装与维护共用的卷布局、实例绑定、文件发布和互斥锁。
  - [\_\_init\_\_.py](operations/__init__.py) — 部署、存储代次与插件维护的预检、备份、恢复和受控切换命令。
  - [application\_maintenance.py](operations/application_maintenance.py) — 生产容器应用的 root PostgreSQL 维护代理；固定配置不交给受限业务工作器。
  - [application\_schema.py](operations/application_schema.py) — 按职责读取应用 PostgreSQL 的安装结构、版本及 DDL 指纹。
  - [database\_descriptions.py](operations/database_descriptions.py) — 按存储职责和完整对象身份查询中文说明；离线入口只读交付资源，不连接数据库。
  - [embedding\_instance.py](operations/embedding_instance.py) — 离线验证本机嵌入实例，只生成新的实例文件，不修改发布候选或现有索引。
  - [evaluation\_postgres.py](operations/evaluation_postgres.py) — 安装并维护独立评测暂存 PG；正式评测结果留在知识库，内部历史不备份、不跨执行保留。
  - [plugin\_transition.py](operations/plugin_transition.py) — 插件维护入口：使用登记的 migrator 和实例运维锁登记 MCP 部署与停用策略。
- **[plugins/](plugins)**
  - [\_\_init\_\_.py](plugins/__init__.py) — 业务插件专项离线校验、评测与真实链路验证命令的脚本命名空间。
- **[postgres\_backup/](postgres_backup/README.md)** — PostgreSQL 全量备份与隔离恢复
- **[release/](release)**
  - [\_\_init\_\_.py](release/__init__.py) — 标准离线包构建、当前发布身份同步与漂移检查脚本包。
  - [source\_archive.py](release/source_archive.py) — 从干净提交制作带离线文件清单的本地 ZIP，输出包的独立摘要。
  - [standard\_package.py](release/standard_package.py) — 构建并核验标准离线包；文件清单来自布局、原锁和实际随版工具。
  - [supply\_chain.py](release/supply_chain.py) — 校验容器镜像、内置 Dockerfile frontend、Caddy 与 Action 的统一供应链清单。
  - [sync\_identity.py](release/sync_identity.py) — 读取 `release/current.json`，以 `--check` 比对或用 `--write` 原子更新已登记派生文件。
  - [sync\_runtime\_configuration\_deployment.py](release/sync_runtime_configuration_deployment.py) — 从 Settings 生成标准库可读的部署默认值与现场配置披露投影。
  - [toolchain\_identity.py](release/toolchain_identity.py) — 为 `sync_identity` 渲染工具链元数据，并以只读 CLI 导出清单中的工具链 JSON。
  - [workbench\_ci.sh](release/workbench_ci.sh) — 仅由工作台发行工作流调用。每个阶段使用独立的 GitHub 托管运行器。
  - [workbench\_compose\_images.py](release/workbench_compose_images.py) — 从同一干净提交构建 Linux amd64 单机 Compose 工作台与初始化镜像。
  - [workbench\_draft.sh](release/workbench_draft.sh) — 由 workbench\_ci.sh 的 publish 分支加载。按产品标签查找唯一草稿，上传中断只补缺件。
  - [workbench\_package.py](release/workbench_package.py) — 从锁定的 Linux 工具、源码与工作台清单生成单机标准包的文件树。
  - [workbench\_release.py](release/workbench_release.py) — 离线核对工作台的最终 OCI 内容，并生成或复核同一批次的公开附件。
- **[testing/](testing)**
  - [\_\_init\_\_.py](testing/__init__.py) — 只用于测试的独立进程入口。
  - [mcp\_fixture.py](testing/mcp_fixture.py) — 独立 MCP 合成服务；仅返回只读合成数据，不连接其他业务系统。
- [\_\_init\_\_.py](__init__.py) — 工程、运维与已登记运行合同入口的包命名空间；具体操作由对应脚本模块承担。
- [install\_knowledge\_linux.py](install_knowledge_linux.py) — 通过标准库候选 bootstrap 引导知识安装，不从检出加载正式核心。
- [install\_workbench\_linux.py](install_workbench_linux.py) — 通过标准库候选 bootstrap 引导工作台安装，不从检出加载正式核心。
- [ocr\_evaluation.py](ocr_evaluation.py) — 仓外固定样本 OCR 评测入口；串行调用正式插件，按预先标注范围报告原始计数。
- [validate\_local.ps1](validate_local.ps1) — 执行本地准出；CI 可显式创建隔离 PostgreSQL，前后端依赖均离线消费当前锁定资产。
- [validation\_setup.py](validation_setup.py) — 从发布清单、包布局与离线资产声明读取本地验证的启动配置。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
