# 工作台安装与维护

如果你负责在 Linux 上用完整源码首次安装工作台，请从这里开始。工作台、管理页和 API 共用一个 HTTPS 站点。如果收到的是标准容器包，请先按[核验与解包流程](../OPERATIONS.md#标准包接收与解包)准备文件。

**上线前如何检查**　先确认站点可以访问并能正常登录。然后用普通成员账号选择一个已发布的智能体，提交一项[纯文本任务](../../docs/getting_started.md#发出第一条消息)，在任务中心查看结果。如果团队需要协作，再用有权限的成员账号试一次，确认参与的智能体和各步骤的先后顺序符合预期。知识库、OCR 和外部工具请按[服务依赖](../../docs/governance/capabilities.md)逐项启用和测试。

## 安装与日常使用

**准备主机和依赖。** 请选择由你管理的 Linux amd64 环境，准备 root 权限、systemd、Docker、独立的应用数据库和存储空间、证书及新密钥。可以先[只安装受管工作台](#只安装受管工作台)。启用知识库时，还要准备专用数据库、索引、扫描和嵌入服务。只有选择受管 GPU 嵌入时，才需要确认分配给该实例的设备。

从已校验的源码根目录运行 `./lyfk instance --help` 和 `./lyfk instance init --help` 查看参数。首次解压后可执行 `chmod +x lyfk`。需要 PATH 中的 uv 与 `.python-version` 锁定的受管 Python。

安装器使用事先准备好的构建产物。源码包不含操作系统、离线 wheel 集、预编译页面、镜像、模型、密钥或站点证书。请对照[部署材料](../README.md#安装前核对)和[实例配置](../../docs/governance/instance-configuration.md)，把示例中的绝对路径改成本机路径。务必使用新目录和空存储，不得复用其他实例的端口、服务身份或数据卷。

### 只安装受管工作台

需要团队 HTTPS 站点、独立账号或后续知识扩展时，可先安装无知识库的受管实例。只想本机试用时使用[单机包](../quickstart.md)，它自带网页和运行时，不读取本节配置。

准备工作台配置、应用数据库、正式环境文件、同一提交的后端构建目录和前端制品。将 `knowledge_instance_resources` 明确设为 `null`，省略 `knowledge_root` 和 `knowledge_run_ref`。不提供知识配置和任务资产。不要提交空壳的知识服务、占位端点或模型。已选择知识服务时则必须完成其全部绑定。

```sh
setup=/srv/lyraflock/inputs
set -- --config "$setup/workbench.json" \
  --candidate-build-context /srv/lyraflock/build/context \
  --frontend-artifact "$setup/frontend-artifact"
./lyfk instance init "$@" --preflight-static
./lyfk instance init "$@"
```

预检成功后再执行安装。然后完成[管理员引导](#账户引导与管理)，核对账号、模型和历史记录。此时无需知识侧 PostgreSQL、Qdrant、TEI、CDI 或 GPU。要在首次安装中一起启用知识库，请改用下方的组合安装流程。

### 在受管实例中启停知识库

本节仅适用于同一构建的受管实例。切换前停止接收新任务，处理待补充、排队和运行中的任务，再停工作台。保留应用数据库与受保护实例清单。使用安装生成的 `installation.json`。以下路径均应替换为本机实际值。

```sh
cfg=/srv/lyraflock/config/workbench/installation.json
setup=/srv/lyraflock/inputs
./lyfk instance stop --config "$cfg"
./lyfk instance knowledge --config "$cfg" --prepare "$setup/knowledge.json" --task-assets "$setup/task-assets.json"
./lyfk instance knowledge --config "$cfg" --prepare "$setup/knowledge.json" --task-assets "$setup/task-assets.json" --confirm
./lyfk instance knowledge --config "$cfg" --enable /srv/lyraflock/knowledge
./lyfk instance knowledge --config "$cfg" --enable /srv/lyraflock/knowledge --confirm
./lyfk instance start --config "$cfg"
./lyfk instance status --config "$cfg"
```

未加 `--confirm` 时只预览，检查通过并确认归属后再执行下一步。`--prepare` 准备本实例的知识资源，`--enable` 读取知识安装根目录并切换绑定。预检或准备失败时，检查已生成的目录、单元和端口，保留原实例及失败现场。切换后确认旧账号和会话仍可读，再用合成资料验证上传、发布、来源页和撤权。

要停用时，采用同样的排空和停机步骤。先运行 `./lyfk instance knowledge --config "$cfg" --disable`，核对后再加 `--confirm`。重新启动，确认知识功能已停用。已有资料、索引、账号和权限保留。重新启用只使用原登记目录和同一身份，无需重复准备。停用不能把受保护的历史资料变成公开内容。

### 从空环境到首次登录

下面以首次同时安装工作台和知识服务为例。

1. 根据[安装文件清单](#准备四项安装输入)备齐四项输入，确认[运行身份](#配置与运行身份)、[站点证书](#https-证书核对)和[制品](#制品准备与安装顺序)均与本次安装的实例匹配。
2. 在同一终端中执行[静态预检与安装](#静态预检与安装)。如果预检失败，请根据提示补齐文件、解决冲突或修正权限。如果安装已经开始，请保留出错时的现场。
3. 后续操作请使用安装时生成的 `installation.json`。按照[停止、核对与首位管理员引导](#账户引导与管理)的步骤停止服务，确认所有相关进程都已停止写入，再创建首位管理员。重新启动后，检查服务状态。
4. 用信任站点证书的浏览器[登录并修改初始密码](#首次登录与任务检查)。接入模型后，再提交一项实际任务，确认能收到回答。

日常维护可直接查看[运行状态与日志](#运行状态与日志)、[数据库维护](#postgresql-数据维护)、[OCR 存储](#ocr-存储与隔离部署)或[同版本空目标恢复](../OPERATIONS.md#全新安装与同版本恢复)。

### 准备四项安装输入

从[三份完整 JSON 示例与核对命令](installation_inputs.md)开始。示例只展示结构，不能直接用于安装。请管理员与构建负责人对照同一提交准备以下材料。

1. **工作台配置**　`workbench.json` 记录源码根、站点与证书、运行账号、数据库、存储和知识实例。按现场分配填写。已有编译配置时改用 `--instance-generation`。
2. **知识配置**　`knowledge.json` 记录新运行的 UUIDv7、知识资源、嵌入服务选择、客户端或完整模型材料、镜像及构建摘要。和工作台核对源码根、知识根、运行标识及资源声明。
3. **任务资产**　`task-assets.json` 指向 Python 运行时、项目构建上下文、镜像验证记录、两个 OCI 目录、ClamAV 特征库及查询资产。核对后端账号名和模型环境。
4. **网页制品**　在同一干净提交的 `frontend/` 执行 `npm ci` 和 `npm run build`。把 `dist/` 内的全部内容交付到 `frontend-artifact/`，直接包含 `frontend-build-manifest.json`、`index.html` 和 `assets/`。

### 配置与运行身份

安装使用已锁定的 Python 与 Caddy，并由 root 提供独立的安装 JSON 和正式 Settings 环境文件。
持久工作台环境使用实例登记的宿主 Python；解释器、标准库及其父目录由 root 管理，虚拟环境必须基于该解释器创建。
安装器只创建专用虚拟环境。已有环境、安装登记、知识服务数据、容器或服务名称冲突时，保留现场并停止。
应用库和知识库的[空库要求](../OPERATIONS.md#全新安装与同版本恢复)涉及默认模式中的对象、独立大对象及数据库配置。准备阶段请分别核对。
组合输入预检使用管理员受信 bootstrap 创建的私有临时候选环境，核验后释放，不成为服务或 helper 的运行路径。
首次组合预检从同一应用资源声明导出 backend、gateway 的账号名称和 UID/GID，核验名称与数值同时空闲或完整一致。
模型配置预检在真实子进程中降为已核定的 backend 数值身份读取原凭据，账号尚未创建也不借用 root 读取权限。
两侧输入通过后，工作台安装器在实例锁内创建两个系统账号，知识安装再复核账号和数值身份。
`--preflight-static` 不创建账号；独立知识安装和实际知识安装均要求应用账号已经存在。
安装 JSON 的字段和交叉校验见[工作台安装配置](../../src/app/composition/workbench/installation.py)。
`public_origin` 是浏览器实际使用的 HTTPS 地址，`https_listen_host` 与 `https_listen_port` 为网关监听。
`listen_host` 与 `listen_port` 为应用监听，按主机网络边界配置。反向代理须保持站点的 Host 与同源请求信息。
源代码、工作台数据、知识库及受管凭据使用互相隔离的路径。
数据根由 `application_instance_resources` 登记的 backend UID/GID 独占，权限为 `0700`。若其专用父目录尚不存在，安装器仅创建这一层并设为
`root:root 0711`，使服务账户和知识维护均能进入数据根而不能列举父目录；对已存在、仅含本数据根的
root 私有父目录也可作同样修复。共享祖先目录（如 `/srv`）不改权限；其原有权限必须允许服务账户逐级进入，
且满足知识维护对 root 所有权的要求。
包含其他内容且服务账户无法进入的私有父目录会在静态预检阶段拒绝，不会被安装器接管。
既有 root 所有的数据根仅在 `root:root 0700` 且为空时按中断安装恢复；已有应用账户数据保持原内容。
精确连接信息只保存在现场配置中。
组合安装时填写 `knowledge_root`、`knowledge_run_ref` 和 `knowledge_instance_resources`，后者与知识安装的 `instance_resources` 完全一致。账户和资料不写入仓库。

`protected_instances_file` 必须指向同机保留实例的 root 保护清单，使用与正式部署及知识安装相同的
[`lyraflockProtectedInstances/v1` 格式](../../deploy/OPERATIONS.md#同机实例保护清单)。预检核对工作台、
知识、配置、运行制品和 PostgreSQL 根，以及网关、应用、知识管理、数据库所需的端口与网络。
首次输入可省略 `protected_instances_digest`，预检后将原文摘要写入安装记录；已有摘要必须匹配。
其他实例停机不解除资源保护。为新实例选择空闲且不在保护清单内的端口。

`formal_environment_file` 指向供 systemd `EnvironmentFile` 使用的单链接普通文件，由 root 持有，权限为
`0600`，非空且不超过 64 KiB；读取期间内容与文件身份须保持稳定。文件须位于
本实例 backend 服务账户可逐级进入的受管目录中；父目录由 root 持有且其他用户不可写，不能把文件放在
服务账户无法进入的 root 私有暂存目录。路径使用规范的 ASCII 绝对路径，只含字母、数字、`_`、`.`、
`-` 和 `/`，由安装器写入 systemd 单元。仅填写已登记的 `LYRAFLOCK_AI_*` 设置。
凭据通过受保护的文件提供。数据库信息和存储代次必须与安装声明、数据库身份及当前密钥文件一致。
模型、插件和网络设置见[配置字段](../../docs/governance/configuration_reference.md)。
安装前校验文件语法、路径、运行资产及证书。启动时只解析一次 Settings；必需知识依赖失败会使整个
应用拒绝启动，空知识库或待校准不会。

同一 Settings 环境文件通过 `LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE` 指向受管插件配置。
启用只读 MCP 后，模型按本轮授权目录选择工具。使用工作台能连通且已配置出站授权的地址。
工具调用受根任务剩余预算限制，预算耗尽后停止外呼。

### HTTPS 证书核对

站点证书 SAN 须覆盖 `public_origin` 的主机名或 IP。`--preflight-static` 预检核对有效期、私钥格式、
文件身份及公钥配对，不发布服务制品或变更服务。
TLS 私钥源须位于 root 持有且其他用户不可写的父目录，文件为 `root:root`、单链接、权限 `0600`。
专用 CA 的私钥保存在受限非运行目录。工作台只接收站点证书与对应私钥。

现场核对还包括证书链和服务器用途；以下命令分别验证信任链并显示有效期、SAN 与用途，证书路径取实际配置：

```sh
openssl verify -purpose sslserver -CAfile /absolute/ca.pem /absolute/server.pem
openssl x509 -in /absolute/server.pem -noout -text
```

### 制品准备与安装顺序

首次安装前核验任务资产、知识服务配置、站点证书、密钥、正式环境和 Caddy。
宿主使用 [供应链锁文件](../../release/supply-chain.lock.json) 中 `tool_archives.caddy.platforms`
登记的 Linux amd64 官方压缩包。先核对包摘要，再解压到受管位置。容器内独立构建的网关具有不同的模块标识。
请按[知识任务运行时准备说明](../../docs/knowledge_base/contract/specifications/delivery_and_operations.md)
从同一提交并已核对摘要的 `project-service` 镜像导出 `/usr/local`。
`task-assets.json` 中的 `python_runtime_root` 指向直接包含 `bin/` 和 `lib/` 的独立导出目录。
安装器会核对 `libpython3.12.so.1.0`、标准库及 `lib-dynload/` 中的扩展模块，执行解释器能力探针。

仅受管 GPU 嵌入预检只读查询 `nvidia-ctk cdi list`。`installation_gpu_cdi_unavailable` 表示工具无法执行或
设备列表中缺少与 `embedding_gpu_uuid` 精确匹配的 `nvidia.com/gpu=GPU-…`。请核对宿主的 CDI 登记及分配的设备。
静态预检在临时环境核验两侧输入，不创建系统账户。`--admin-username` 仅可在静态预检时核对拟用的管理员账户名。
Caddy 预检核对锁定版本的 `version` 输出，以及符合官方发行版的 Go `build-info` 元数据结构
（唯一的 `path caddy`、主模块、核心依赖版本和模块摘要）；发行来源的签名与压缩包哈希由仓库外资产准备证据负责。

工作台 backend/gateway 的独立 UID、GID、账户名和服务名由同一 `application_instance_resources` 派生；
知识任务的 operator identity 必须与登记的 backend 身份匹配。安装器拒绝身份冲突，不复用固定全局工作台账户。
两个不可登录账户分别运行应用与 HTTPS，安装过程核对数值身份和最小目录权限。
安装器将输入证书和私钥复制到实例的 `tls` 目录。证书轮换使用已登记的运行路径，保持配置、属主和权限不变。
重启前核对受管配置和维护凭据摘要。已登记的运行材料有缺损时，保持停止状态并按同版本恢复流程核对。

#### 核验安装输入

使用三份实例声明时，将 `./lyfk config compile` 生成的本机目录通过 `--instance-generation "$generation"` 传给工作台安装器。安装器核对本机身份、安装实例和文件摘要，静态预检也读取该目录。安装时从同一份输入发布环境、插件和模型目录，并复用声明的物理锁。`--config` 与 `--instance-generation` 二选一，候选 wheel、前端制品、知识安装和 TLS 材料均按下文准备。文件归属和权限见[实例配置手册](../../docs/governance/instance-configuration.md)。

安装入口的 `--help` 可直接查看所属角色的参数。参数通过校验后，标准库引导进程一次读取安装配置，
从任务资产的既有构建清单选择唯一项目 wheel，并解析实例资源。
候选 wheel、manifest 及其父目录须由 root 持有且无组/其他写位；候选代码只在这项检查后执行。
标准库入口核对摘要、RECORD、锁定工具链和受信角色源码身份，再离线安装依赖及核心。
`-IBS` 新解释器核对配置内容、manifest 和 wheel 的摘要后，将已读配置交给实例安装器；
实际安装还核对环境内文件与选定 wheel，不消费调用解释器的模块缓存或 `.pth`。
工作台服务从安装的 wheel 启动，管理命令与受限的宿主辅助程序单独定位本次发行的 `deploy/` 和 `scripts/`。
请保留配套发行目录，使用本实例全新创建的专用 Python 环境。
只读预检同样核对离线 requirements、依赖 wheel 字节及清单中的完整文件集合，请在初始化前补齐缺失的文件。

知识首装在登记的 `runtime_root` 下创建独占临时环境，供原生依赖加载；
知识安装器发布 `runtime_root/python`，安装进程结束后释放临时环境。
引导器在核对 root 归属后，将登记的运行根及本次补建的代码父目录设为 `0755`。
知识入口准备资源声明中的父目录，工作台使用自己的运行根。
其他既有祖先目录只核验，不改变权限。
调用方可保持 `umask=077`：临时安装环境与私有输入保持私有，公开运行代码的权限由安装器明确发布。
工作台在 `application_instance_resources.runtime_root/python` 中安装 wheel，禁止使用其他实例的环境。
知识实例资源记录 schema 3 分别登记各实例的查询配置、安装级网络计划和安装校验记录，后端只读取所属实例的记录。导入准备、原文预览、
工作台安装和正式查询均从同一资源映射读取当前候选；共享数据和 Secret 的位置保持实例语义。
组合首装同时提供 `--knowledge-config`、`--task-assets` 和 `--frontend-artifact`。
应用与知识服务须指向相同的知识实例和资源，并绑定本次构建的制品及源码提交。
知识安装的 `service-installation.json` 与 `task-assets.json` 均来自实际消费的输入，
前者补入容量策略、保护摘要与候选身份。
应用核心、工作台服务端和组合入口来自专用环境中的同一份 wheel。
安装器按 `pyproject.toml` 的仓库布局投影安装工具和部署代码，核对导入路径与源码身份。
使用源码 ZIP 时保留同一提交的 `release/source-manifest.json` 及所有受管文件，避免把本机虚拟环境复制到安装节点。

#### 运行时权限和安装失败

安装器对指定实例加锁，核对资源归属、挂载、容器、端口和服务状态。预检不停止现有服务。
知识镜像和查询服务装配后，工作台发布受限宿主程序、策略和绑定并执行 daemon-reload。
随后核对运行挂载和任务启动器，发布当前基线并激活知识服务。
装配或激活失败时仅收回本次单元的激活授权。保留故障现场以核查写入范围，不以第二次安装覆盖原目录。
完成首位管理员引导后使用受管 `start` 启动工作台，评测定时器须另行满足校准条件。
页面刷新及业务请求不重复执行安装或全量字节检查。

原生安装器同时交付服务账户私有的插件状态父目录；插件运行时只创建自己的控制叶目录。
查询探针的固定目标父目录由服务私有只读挂载提供，不继承其他实例在宿主上设置的 ACL。

启动时先核验实例、管理员、依赖、维护状态及应用监听，再启动 HTTPS 网关。
运行状态与业务可用性分开检查，须同时确认服务就绪、证书链受信、浏览器可登录和实际任务成功。
分配端口前核对占用方和同机保护清单。不要停止未归属本实例的进程。
资料分享调整和在线清理不调用该停启流程，其事务和并发边界见[应用在线清理](../../docs/knowledge_base/contract/specifications/delivery_and_operations.md#应用在线清理)。
构建受理只从应用已有挂载的候选锁与摘要清单核验增量兼容身份，不读取控制容器专用运行记录；
控制容器仍消费 launcher 发布的基线。两类入口共用构建逻辑，各自保持原文件访问边界。
同一预检还核对布局声明中全部非 wheel 包的 Python 源码：
实际导入目录及其上级目录须由 root 持有且其他用户不可写，执行用 `.py`、`.pyc`、`.so` 文件也须如此；
源码根及导入目录须允许工作台服务账户列出和进入，外部父链须允许穿越，导入文件须可读。
静态预检用现有服务账户的实际 UID 对这些路径分批执行只读访问探测，包含 ACL 效果，
不导入应用或读取源码内容；账户尚未创建时，只接受其他用户也能读取的源码权限。
常见配置为目录 `0755`、文件 `0644`；已建账户也可通过归属其组的 `0750`、`0640`
授权。服务账户不能访问的 `0700` 检出或 `0600` 导入文件会在业务配置与 helper 发布前被拒绝；
可在新实例装配前显式执行只读预检。
选定制品实际安装的核心、依赖、元数据、资源及目录同样进入服务 UID 的访问探针，安装后不能只核对源码可读。
前端依赖和临时构建目录不参与 Python 角色源码投影。安装时单独核验前端制品与后端 wheel 的源码提交和文件摘要。
安装器读取[网页制品](#准备四项安装输入)后创建服务用的 `site/`。制品与父目录应由 root 持有，不允许组或其他用户写入。

### 静态预检与安装

以 root 身份在已核验的源码根目录执行。`setup` 指向[准备好的输入](installation_inputs.md)，可按现场调整。

```sh
# 定义安装输入，所有文件和目录须事先准备并通过归属核验
setup=/srv/lyraflock/inputs
set -- --config "$setup/workbench.json" \
  --knowledge-config "$setup/knowledge.json" \
  --task-assets "$setup/task-assets.json" \
  --frontend-artifact "$setup/frontend-artifact"
./lyfk instance init "$@" --preflight-static
```

**组合安装通过条件**　命令退出码为 0，工作台与知识侧报告均含 `"status": "verified"` 和 `"scope": "static_installation_inputs"`。只看到第一份成功报告时，继续检查后续输出。此时服务还未启动。

**预检未通过**　查看首个失败的 `reason` 和提示，修正后重复预检。

- `candidate_input_unavailable` 可能涉及缺件或读取失败，先逐项核对输入路径、属主、权限、构建清单和唯一 wheel。
- `candidate_combined_configuration_mismatch` 先对照两份配置的目录、运行标识、源码提交、清单与 wheel 摘要。`candidate_combined_instance_mismatch` 需核对两份知识资源声明。
- `installation_gpu_cdi_unavailable` 请核对已分配设备的 CDI 登记。端口、账户或保护清单冲突时，重新分配资源，保留同机实例。

预检全部通过后，在同一个 shell 中安装。

```sh
./lyfk instance init "$@"
```

使用编译后的本机配置时，以 `--instance-generation "$generation"` 替换 `--config "$setup/workbench.json"`。
两个参数互斥。预检不会代替安装，也不会提前创建系统账号。

### 账户引导与管理

浏览器账号保存在工作台的独立账号库中。Linux 账号只用于运行进程。
首次引导创建平台管理员；后续账户通过工作台账户管理用例新增、停用、重置密码和调整组织、部门、角色。
宿主入口只承担首次引导与应急恢复，身份规则与页面共用，不能停用最后一个有效平台管理员。
安装器同时发布固定的 `operation-authority` helper：它核对当前安装身份后，按原操作与数据库请求摘要
从本地账号库读取原主体的当前权限交集，通过既有认证 broker 交付最小主体与职责，不返回会话或凭据。
内容 broker 保持空网络命名空间，通过继承的窄 Unix socket 向宿主请求固定原操作的权限裁决。
宿主 helper 使用独立只读身份池核对原账号关联。人工发布子操作的父身份由知识控制角色读取并核验。规则发布使用控制库记录的空间规则及原上传，不向 helper 索取规则制定人的账号身份。
账号库连接与凭据不交给内容 broker 或父工作器。共享知识核心用自身受限的知识数据库连接
核对原摘要、主体、组织和权限上限；导入角色只核验导入，构建采用由控制角色负责。
账号确定失权返回 `operation_actor_unavailable`；身份读取或核验暂不可用返回
`operation_authority_unavailable`，保留原操作供恢复后重试。该辅助程序按需运行。
本机 `show-config` 和 `reset-password` 只核对相应用途需要的安装与账户合同；页面制品身份缺失或
聊天数据损坏不阻止配置查看和账户恢复。`serve` 仍要求有效的受管前端身份，再装配页面与任务运行资源。
知识安装器会启动持久组件。首次空账户安装工作台后先执行受管 `stop`，确认本实例入口、知识组件、任务和归属当前 run 的独立容器均停，再由宿主 root 执行受管 `bootstrap-admin`，将随机凭据独占交付到仓库与数据根之外、root 独占的私有目录。凭据先在同目录临时文件耐久落盘，再无覆盖发布完整待交付文件，最后创建账户；发布后的交付中断用同一命令和同一目标恢复，若账户或文件身份不符则停止，不重新生成密码。发布前中断留下的未使用残片仅在账户仍为空时清理。
初始凭据交付完成后显式执行 `start`。已有管理员的实例不能重复引导。
密码不进入命令行参数或日志，没有默认密码；`reset-password` 仍要求本机交互输入，并撤销所有现有会话。

`lyfk instance` 通过安装记录定位固定的 `manage-workbench`。管理命令的 `--config` 必须是
`application_instance_resources.config_root` 中的 `installation.json`，不能传入准备阶段的草案。
下例由本机 root 在源码根目录执行，凭据目录必须独立、受保护且不在仓库和数据根中。

```sh
installed=/srv/lyraflock/config/installation.json
./lyfk instance stop --config "$installed"
./lyfk instance status --config "$installed"
```

确认相关写入已经停止。以下命令仅在首次引导执行一次，密码文件必须尚未存在。

```sh
./lyfk instance bootstrap-admin --config "$installed" \
  --admin-username admin --admin-department-ref platform_operations \
  --password-file /root/lyraflock-private/first-admin.json
./lyfk instance start --config "$installed"
./lyfk instance status --config "$installed"
```

### 首次登录与任务检查

| 检查       | 成功标志                                                                                       | 未通过时                                                                                                          |
|------------|------------------------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------|
| 服务与站点 | 服务状态正常，浏览器信任 `public_origin` 的证书，能够打开登录页                                | 查看[运行状态与日志](#运行状态与日志)，再检查[地址和证书](../edge_security/CLIENT_TLS.md)                         |
| 管理员     | 通过安全渠道获取凭据并登录，能打开「管理与设置」中的「账号管理」，再从「账户设置」更换初始密码 | 请先确认操作的是哪个实例，再查首次创建管理员时返回的记录。不要反复初始化，也不要把凭据写进聊天、命令或日志        |
| 模型       | 在「模型配置」中能找到可用的对话模型，且已选好默认模型                                         | 按[注册与准备](../../docs/governance/model_configuration.md#在工作台注册模型)的说明检查服务、凭据和模型支持的功能 |
| 任务       | 新建对话，使用虚构资料[检查回答中的引用是否指向原文](../../docs/getting_started.md)            | 在任务中心查看状态和当时那一轮的结果，分别排查模型、附件读取和访问权限                                            |

请分别记录每项检查的结果。能打开登录页，只能说明站点可以访问。还要根据已启用的服务，分别测试模型调用和知识库查询。

### 维护已有实例

以下为独立的维护命令，请按需选择。重启或停止前先排空在途工作。

```sh
./lyfk instance logs --config "$installed"
./lyfk instance restart --config "$installed"
./lyfk instance status --config "$installed"
./lyfk instance stop --config "$installed"
```

下文使用的 `WORKBENCH_MANAGE` 指安装记录中 `application_instance_resources.runtime_root/libexec/manage-workbench` 的绝对路径。
`lyfk instance plugins` 和 `lyfk instance model` 可将命令参数转交给同一绑定入口。

本机交互密码恢复使用登记的 `runtime_root/python/bin/python`，以本实例 backend 账户执行
`-IB -m lyraflock_server.native --config <本实例 installation_path> reset-password`。

插件管理同样经过固定安装入口，支持 `list`、`status`、`validate`、`enable`、`disable`、`refresh`、
`operation`、`configuration`、`configure`、`validate-draft`、`probe`，以及 `register`、`resume`。
部署声明路径从本实例 `formal_environment_file` 的唯一 Settings 字段读取，
控制 socket、存储代次与运行根从同一安装记录派生，不接受另传 `--runtime-root` 或其他实例配置。
`list` 与 `validate` 可用 `--plugin <PLUGIN_ID>` 只查询指定插件。
登记和恢复从同一安装记录读取 PostgreSQL 登记、数据根和部署声明，复用唯一 migrator 与维护锁；
参数及中断处理见 [MCP 实例维护](../../docs/plugins/mcp-operations.md)。

```sh
"$WORKBENCH_MANAGE" plugins list
"$WORKBENCH_MANAGE" plugins status '<插件ID>'
"$WORKBENCH_MANAGE" plugins validate
"$WORKBENCH_MANAGE" plugins enable '<插件ID>'
"$WORKBENCH_MANAGE" plugins disable '<插件ID>'
"$WORKBENCH_MANAGE" plugins refresh '<插件ID>'
"$WORKBENCH_MANAGE" plugins operation '<原操作ID>'
"$WORKBENCH_MANAGE" plugins configuration time_calibration
"$WORKBENCH_MANAGE" plugins configure time_calibration --configuration-file /absolute/configuration-update.json
"$WORKBENCH_MANAGE" plugins validate-draft research --configuration-file /absolute/mcp-update.json
"$WORKBENCH_MANAGE" plugins probe research --configuration-file /absolute/mcp-update.json --operation-id research_probe_1
"$WORKBENCH_MANAGE" plugins register research --operation-id register_research_1 --expected-revision 0 \
  --deployment-file /absolute/plugins-proposed.json --preview
```

`configure`、`validate-draft` 和 `probe` 的文件包含 `expected_revision` 和 `configuration`。修订须为正整数，
配置类型须符合所选动作。文件无法读取、解析或通过本地请求校验时，命令返回 `plugin_configuration_invalid`（退出码 1），请求尚未发送。
控制服务返回的校验错误使用退出码 2；保存与资源受理的回执含义见[插件资源启停与失败恢复](../../docs/plugins/README.md#资源启停与失败恢复)。
修订冲突时，先重新读取其他管理员已保存的配置，再提交修改。
`configure` 返回已保存的配置修订；保存结果未知时，用同一 `"$WORKBENCH_MANAGE" plugins configuration <PLUGIN_ID>`
核对当前内容和修订，不直接重发。可选 `--operation-id` 只关联可能发生的资源转换，不能复用已占用 ID；
未查到回执不能证明配置未保存，时间校准配置也不会创建资源操作。插件运行状态另用 `plugins status` 查询。
`validate` 核验已部署声明；`validate-draft` 纯校验指定草稿，不读取秘密或连接远端。
`probe` 仅检查 MCP 协议和目录元数据，按部署预算读取凭据、建立并清理临时连接，不保存或启用草稿，也不调用业务工具。
示例中的 `research` 须替换为 `plugins list` 中的 MCP 实例身份；探测结果用 `plugins operation research_probe_1` 查询，
只有清理完成后的 `completed` 回执表示本次元数据探测成功，不代表业务授权或业务调用通过。

宿主启停按 revision 核对并更新实例持久化策略，再通过私有控制端点应用。已登记 MCP 的策略若已是相同期望状态，
沿原修订提交资源操作，不追加相同策略。
`refresh` 显式排空并重建单个插件资源。这些资源操作提交超时后查询同一操作 ID，不能把客户端断开当成失败重发。变更无需重新加载任意代码，
业务实现仍来自本次安装的固定代码版本。

通过安装配置中的 HTTPS 地址登录。浏览器必须信任环境证书；私有证书使用内部信任链。
会话空闲 30 分钟或最长 8 小时后重新登录；后台轮询不续期。修改密码、退出或撤销会话后清空页面内容。
已受理的知识操作由宿主服务继续执行，不随浏览器退出而取消。
工作台所有人读时刻固定标注上海时间；使用期限按上海墙钟输入并严格转换为 UTC 时刻提交。
资料自身的 `business_timezone` 仍取已确认的来源版本，不随工作台显示时区改变；既有期限不自动改写。

### 运行状态与日志

#### 数据库客户端通道

数据库客户端通道由同一宿主管理入口负责。SSH 转发连接宿主 `127.0.0.1:<application_instance_resources.database_admin_port>`；
systemd socket 按需启动 `systemd-socket-proxyd`，直接连接实例登记的 PostgreSQL 地址和端口，
代理目标与精确宿主 HBA 来源共同来自 `KnowledgeServiceEndpointsV1`。控制容器独占控制地址；
客户端通道只负责转发连接，数据库角色、SQL 权限和凭据由数据库认证决定。

安装器发布 socket/service；工作台 `start`、`stop` 同步启停通道。独立操作如下：

```sh
"$WORKBENCH_MANAGE" database status
"$WORKBENCH_MANAGE" database logs
"$WORKBENCH_MANAGE" database stop
"$WORKBENCH_MANAGE" database install
"$WORKBENCH_MANAGE" database start
```

`database install` 只发布配置并重载 systemd，不主动打断已建立的连接；切换须先明确停用通道。
`database remove` 停用并删除两份已核实为本安装器拥有的 unit，保留数据库、角色和业务数据。
已有手工代理配置须先备份、核对归属和内容，再由管理员在维护窗口接管；安装器不覆盖无归属文件。

#### 运行概况与关联身份

“系统日志”的运行概况展示当前安装、各组件进程、实际知识数据容量和安全事件时间线。业务状态仍来自原操作详情；
进程返回、日志阶段完成和知识版本可启用各有独立含义。可按来源、级别、时间、Trace、操作或任务引用筛选，
原操作继续、重试导入或取消。Trace 仅用于关联已脱敏的运行诊断。
结果筛选与级别可组合，例如 `logs --state failed --level error`。历史事件显示有效级别，并在级别被提升时保留当时记录值。
答案流注明已采集的结束原因，调用记录展示 Span 与已知父 Span。
知识 worker 或发件箱的 UUIDv7 引用使用 `task_ref`（CLI `--task-ref`）；业务 Agent 的
`task_...` 执行引用使用 `agent_task_ref`（CLI `--agent-task-ref`），并可按原请求 `trace_id`（CLI `--trace-id`）联合定位。
模型和 HTTP 调用边界在已绑定应用执行上下文时记录业务任务、轮次、步骤及 invocation。任务引用匹配显式关联字段；
同时提供原请求 Trace 时，纳入该 Trace 下未携带任务关联的链路记录。操作引用与知识任务引用同时筛选时，
两者必须命中同一身份组或同一失败子项；失败子项的发件箱引用不等同于事件顶层任务引用。

#### 时间与服务状态

运行概况、服务执行起止、timer 触发与计划、页内摘要起止和日志接收时间均按秒显示，
使用 `年/月/日 HH:mm:ss（上海时间）`。日志事件的来源时间含小数秒时，列表额外显示三位毫秒。
展开“原始时刻与标识”可查看接口提供的完整 ISO 时间，保留原有的小数秒和时区。
JSON 导出同样保留来源精度，不将页面显示值写回日志。
事件时间取 journal 的实时记录时刻。任务容器的安全事件由宿主转发后进入 journal，
此时展示的是宿主收集时刻，不推断最初容器事件的发生时刻。“日志接收”是页面取得本次结果的时间。
事件排序与维护、服务摘要的起止比较使用实际时刻，保留同一毫秒内的小数秒先后，
不依赖显示文字或 ISO 字符串的排列顺序。
固定组件由安装与后台命令 Owner 派生，服务执行和 timer 调度分别观察；动态操作与评测准备按精确实例展示。
维护 oneshot 持有实际执行进程时显示“本轮执行中”，退出后结合正常等待的 timer 显示“等待下次调度”。
执行失败、调度停用与组件缺失分别说明；timer 当前运行和持久启用状态也分别保留。
运行目录准备服务的 `oneshot + RemainAfterExit=yes` 保持激活表示目录已就绪。
只有有效执行身份、起止时间和退出事实齐备时才显示最近一轮结果；默认 `success/0` 或被回收的历史信息不证明成功。
Schema 和隔离测试入口可以观察未装配依赖；真实组合启动缺少必需知识依赖会拒绝启动。
正常空库、尚未启用版本和待校准分别显示其业务状态，不能据此推断依赖未装配；已声明组件缺失仍会明确提示。

#### 请求失败与安全日志

会话请求返回 `SERVICE_NOT_READY` 时，工作台按同一 Trace 记录一次无正文的失败位置；知识历史读取
将底层合同异常转换成该错误前，也记录同一 Trace 与读取面。知识目录的 PostgreSQL 连接或凭据故障同样记录请求 Trace，安全响应不带驱动细节。
读取提示刷新当前页；提交结果未知时提示核对原操作。客户端错误文本不代表依赖当前仍停机，
应先查对应请求和原操作状态。
各角色可复制本人消息、任务的安全反馈引用；有日志权限的账户可按引用查询关联诊断。
安全字段显示规则身份、材料状态、模型调用状态、阶段、耗时及固定错误码。
读取与核权计量按记录中的版本解释，未采集阶段不补零，无资料操作的成功核权显示身份检查摘要；
阶段、精度与版本含义见[读取与核权计量](../../docs/governance/message_execution_recovery.md#读取与核权计量)。
原提示词和材料正文不会进入时间线。消息早于实际日志保留起点且没有记录时，页面显示保留期已过。
默认最近 24 小时、每页 500 条，最多查询 7 天和每页 1,000 条；单次收集最多 5 秒或 10,000 条扫描记录。
读取器只合并当前安装登记的工作台与知识服务 namespace 的持久、运行中和轮转 journal 文件，再按 unit 筛选。
只读取所属实例登记的 namespace。单来源缺失会列明所在来源，仍可交付其余来源的命中；所选来源全部缺失时返回不可读。
触及限制时返回部分结果及继续游标；日志不可读、未登记格式、记录损坏和游标已回收分别提示。
事件来自对应 unit 和执行身份。HTTP 及操作终态复用正式机器关系；阶段失败至少为 error，观察质量
故障至少为 warning，不降低已核更高级别。外部日志可保留来源级别而仍未分类，级别不证明原因已确认。
已登记类别包括 Caddy 生命周期、管理端点关闭、上游拒绝连接与响应复制中断，以及 TEI hostname 回退、Qdrant
初始化标记失败和 PostgreSQL HBA 明确拒绝；返回字段不包含路径、主机、账号与自由正文。
响应复制中断按安装声明的上游、字段和传输原因核验，涵盖 HTTP/2 流已关闭、读取上下文取消和 TCP 写入连接重置。
工作台只显示警告类别与耗时，TCP 地址留在原日志中。Uvicorn 的非法 HTTP 请求固定告警单列为协议告警。
这两类告警均不归入正常生命周期摘要。未知内容会阻断完整历史核验，业务任务的取消状态由任务回执确定。

导入与构建状态只返回原操作引用、状态和固定失败码，`status_detail` 不进入导出。维护失败先经知识
领域结果校验，再保留原操作、outbox、任务类型、阶段、失败码和十进制尝试号；操作与任务联合
筛选必须命中同一身份组，命中子项有标记，整批仍保留。失败子项使日志至少为 error，不据此裁决整个
操作的业务结果。导出合同为 `schema_version=2`，与 HTTP 和生成 TypeScript 共用标准库 DTO。

#### 摘要、刷新与导出

已核正常、无操作关联的信息与调试类别在扫描页内摘要，包括服务生命周期、Qdrant 启动横幅和持久容器名称回显。
固定结构、处理数为零且无工作器失败的正常维护结果另行汇总。警告、错误、未知和
损坏记录逐条保留；原 journal 不改变。页面诊断字段与完整保留日志的清理证明各自核验，不能互相替代。
响应共用 4 MiB 预算，先计入可选概况、分页元数据和最长游标，再按完整事件与摘要增量计量；超限候选留给下一页，
不拆事件或截断失败数组。首次 partial 无游标时可从同一位置重试。
概况在页面可见时立即读取，此后每 10 秒刷新；读取失败保留上次快照并标明陈旧，首次失败也会重试。
日志每两秒按独立游标跟随；历史续页与增量位置分别保存，同类读取最多一个在途请求。
关闭跟随仅暂停日志；切后台、离开页面或退出后取消读取，恢复前台立即刷新概况。
概况与日志分别显示时间、读取错误和恢复结果。刷新概况保留日志位置；游标回收后用“重新读取日志”建立新位置。
页面最多保留 2,000 条事件；摘要仅覆盖本次页面会话最近 100 个含摘要的扫描页，更多记录需缩小筛选范围。
维护结果和导入／构建结果按固定单元与完整领域格式解析，既识别 Docker 直接输出，也识别宿主 launcher 重发的公开输出。空维护仅在零处理、零工作器失败且来源级别正常时汇总；告警、失败和损坏格式逐条保留。

时间线按统一严重度映射略去本服务账户、固定入口和参数完整匹配的 sudo 正常会话、诊断读取与状态检查审计；notice、info 和 debug 均属于可略去的正常级别。告警及更高严重度、身份不符和未知命令仍逐条保留。这些审计仍留在原 journal，并参与永久删除的完整日志核验。
导出包含同一筛选的一页安全事件和轻量概况，附实际时间窗、部分结果原因及游标；不复制问题、回答、材料、prompt 或凭据。

#### 日志保留与清理核验

部署 journal 配置模块从本实例资源清单派生唯一 namespace，并生成安装配置与页面策略说明。
页面明确区分预期安装策略上限和 journal 索引的实际可查范围，容量或轮转可能使日志提前回收；最长保留期不保证每条日志存满该时长。
服务和任务使用该 namespace；创建宿主挂载的安装与准备服务仍在宿主命名空间。
容器继续保留原有容量受限缓冲，任务回收时删除。导入与构建监督者流式转发符合诊断合同的阶段及异常位置，
日志输出失败不改变业务状态。永久删除核验读取当前安装的完整保留日志，不使用页面时间窗、分页或数量上限。
工作台的收件、准备、导入结束计时也进入完整核验。它们只携带阶段、状态、上传操作引用和结束时的耗时。
同一安装继续使用其受管 journal namespace；尚保留的历史记录仍进入完整核验，不按新 run 裁剪，也不清空全机日志。
系统执行失败元数据接受 `Failed to execute` 和 `Failed at step NAMESPACE/EXEC spawning` 两种固定形状，
路径必须属于本实例安装的当前服务。失败原因、单元、账户和进程名仍须逐项核对。
任何未登记路径和未知正文都会阻断清理。应先核对原操作、维护任务及外部对象状态，
保全日志与安装证据，再按原任务身份观察和对账；不能删日志、改安装绑定、创建新删除请求或人工标记成功。
未完成的应用删除义务继续保持查询门槛，只有真实清理回执满足后才由既有流程解除。

### 宿主管理与资源清理

宿主 CLI 以 root 执行本实例的 `$WORKBENCH_MANAGE` 固定 helper；它绑定安装配置和专用解释器。
安装器只为已核验的非 wheel 包写入源码导入根，不给正式核心增加源码覆盖。网页不提供宿主启停或重置权限。
`status`、`logs`、`export` 与页面共用诊断读取器，`start`、`stop`、`restart` 复用原服务。
命令等待超时保留原阶段、动作和受管单元；超时不证明原动作未执行，须核对实际状态后接续。
管理员状态读取失败时先恢复账户库、安装绑定或读取权限；只有确认没有有效平台管理员时才提示首次账户引导。
启动复用安装前的持久应用维护账本检查，发现遗留 owner 时要求先对账，不能越过尚未对账的维护写入者。服务启动完成也不代表业务任务成功。
受管清理按实际标签和知识根内挂载确认归属，只处理旧 run，保留当前 run 与服务单元。
先列清单，使用 `--apply` 重新盘点并执行当时的清理范围；其他项目的容器不处理。
网络标签还须对应本知识根实际退休的 run，且所有连接容器均在同一清理清单内；其他候选的空网络保留。
失效准备材料可用重复的 `--remove-asset /absolute/path` 显式选择，仍被安装记录或任何保留容器引用的目录会拒绝删除。

```sh
"$WORKBENCH_MANAGE" logs --operation-ref <操作UUID> --limit 500
"$WORKBENCH_MANAGE" export --source task > /private/diagnostics.json
"$WORKBENCH_MANAGE" cleanup-stale
"$WORKBENCH_MANAGE" cleanup-stale --apply
```

### PostgreSQL 数据维护

应用数据库与知识库 PostgreSQL 分开。应用实例包含 `app_core`、`wb_identity`、`wb_upload`、`wb_ocr` 四个数据域，
以及 `app_ops` 身份和迁移元数据。服务启动时只核验匹配的结构和代次。新实例不得与现有实例共用数据库、端口、凭据或存储代次。

安装 JSON 在 `application_instance_resources` 中登记服务身份，在 `storage_instance_id` 中登记实际提供数据的
PostgreSQL 实例。安装器逐一核对数据库登记、`application_postgres_secrets` 及 `storage_generation`。
接入已验证的恢复候选时，存储身份使用该候选的实例 ID，服务仍使用原有系统账号、单元名和端口。
五个互不嵌套的根分别管理配置、运行制品、应用文件、真实 PGDATA 和 root 专用治理文件。
所有 unit、socket、helper、sudoers、锁与监听端口均从同一资源清单派生。PGDATA 设备和 inode 必须匹配真实目录。
声明解析核对路径格式、实例归属与根之间的隔离关系；root 安装预检检查声明路径的实际重定向。
运行进程按职责读取所需资源；文件读取器核对真实路径和文件身份，固定 helper 执行前拒绝路径重定向，
实际执行沿用各自的 root 或 sudo 授权。

运行 Secret 分别限制为各自域；`identity_reader`、`upload_reader`、`ocr_reader` 只允许读取所属域；
`core_maintenance`、`upload_maintenance`、`ocr_maintenance` 是独立 root 专用维护身份。安装预检逐一核对
Secret 文件所有者、0600 权限、实例、数据库、用途、域及存储代次，不复用知识库角色。
治理根为 `root:root 0700`，包含 32 字节 `governance.key`、加密撤权账本和 `root:root 0640` 的空
`upload-cleanup.lock`。删除会话账本位于应用数据根的 `.local_backups/deletion-tombstones.aesgcm`，
归应用账户所有，在线删除与宿主维护共用该文件。`governance.key` 与应用 `state/backup.key` 的密钥材料
必须一致，应用密钥由数据库首装从治理源发布，服务只读取既有密钥。
安装预检和应用物理清理入口核对目录、文件权限及密钥一致性，关闭备份仍保留这些治理资源。

空库准备与恢复采用统一的[PostgreSQL 存储代次入口](../../scripts/operations/storage_generation/README.md)。
恢复使用已验证的全量物理备份和独立候选实例；发布前核验各域记录、凭据撤销、上传文件摘要、
数据库身份及最新删除与撤权事实。安装器不提供直接清空活动数据库的命令。

在线资料删除由固定宿主 helper 执行。上传先持有 root 治理锁并登记持久范围栅栏，再在事务外清理文件副本，
随后以短事务 CAS 删除记录、独立回读，并完成真实关系重写与 WAL 退休。中断保留原治理操作和写入栅栏，
仅同一范围可以继续；墙钟经过不会自动放行。无关上传不会改变原范围证明。
物理义务按域、原操作及数据库身份分别登记；恢复到新数据库身份后必须重新形成物理证明。

### OCR 存储与隔离部署

OCR 使用独立 `wb_ocr` 域，原图与结果以有界 BYTEA 保存，自动纳入同一应用 PostgreSQL 备份。
安装使用新数据库和新存储代次，不绕过结构版本检查向旧实例原地添加表。角色和 Secret 由
安装声明生成。OCR 运行和模型配置见[专项说明](../../docs/plugins/ocr/README.md)。

安装配置的可选 `ocr_limits` 声明每批图片数、单图字节、像素、支持格式及容量。默认每批最多 20 张、
每张最多 10 MiB 和 2,000 万像素，支持 PNG/JPEG；账号容量为 5 GiB，实例容量为 20 GiB。
图片输入限制可收窄；账号与实例容量可独立配置，实例容量不得小于账号容量。页面从 API 读取实际限制。
七天回收期和 4 MiB 结果上限固定。请在初始化前确认上述安装输入。
插件配置不改变工作台存储策略；达到较小额度时拒绝新增，不删已有历史。

OCR 回收由在线维护分批逻辑清理。外部加密账本与会话共用文件和锁，OCR 使用独立账号、分区和批次记录。
恢复先在数据库事务中重放最新治理事实，提交后再撤销旧认证凭据和浏览器会话、处理上传中断，
完成校验后发布为 `ready`。外部账本锁持续覆盖这些阶段；已永久删除的资料须在开放读取前按账本清理，
不能因恢复旧备份重新出现。备份归档及 WAL 的物理退役仍按备份策略执行，不把在线删除描述为所有副本立即擦除。

使用本实例已登记的 `$WORKBENCH_MANAGE`：

```bash
"$WORKBENCH_MANAGE" ocr-storage
"$WORKBENCH_MANAGE" stop
"$WORKBENCH_MANAGE" ocr-storage --retire --operation-ref "$OCR_RETIRE_REF"
"$WORKBENCH_MANAGE" start
```

`OCR_RETIRE_REF` 是本次维护的 UUIDv7，失败续接使用同一引用。只读盘点分别报告已保存/回收批次、账面
字节、永久删除事实、当前数据库物理证明及仍需独立处理的备份副本。`--retire` 要求停机独占锁，重写
OCR 关系并核对在线 WAL 退休，不在线自动执行整域重写，也不隐式删除备份。

隔离部署必须使用独立账号、端口、根目录、数据库和存储代次，纳入同机保护清单。回退时停止和撤下
该实例，保留已保存资料。模型服务另行停止，顺序见
[OCR 独立推理服务](../../deploy/OPERATIONS.md#ocr-独立推理服务)。

### 容量、构建与评测资源

应用 PostgreSQL 的容量采样独立于知识库容量策略。安装器从同一实例清单派生
`postgres-capacity.json`、固定采样 helper 和带实例名的 systemd service/timer；配置为 `root:root 0600`，
helper 为 `0750`，单元为 `0644`。采样使用 `core_maintenance`，逐次核对数据库身份和已登记 PGDATA 的设备、inode。
首采成功后才启用 30 秒定时器；样本缺失、身份错误或超过 60 秒会关闭普通写入准入，读取和必要清理保留。
helper 只导入已核验的非 wheel 源码根与安装的正式 wheel，不接受请求方指定路径或 SQL。
工作台管理入口停止时，先停本实例的容量定时器，再停采样服务；启动时先恢复持久依赖并完成首采，
随后启动工作台并恢复定时器。启动失败时一并停止采样，其他实例的定时器不受影响。

容量策略由知识安装配置显式选择。缺省 `production` 保持暂停新导入 / 阻止普通持久写 / 紧急状态为 90/60/45 GiB；
`development_workbench` 使用 60/40/30 GiB，仅供内部开发。比较为“低于”，等于阈值仍属于上一档，inode 阈值保持原值。
策略沿宿主和密封任务传递，解析、CAS、派生内容、构建都观察真实数据文件系统；不按 IP、目录名或网页参数推断环境。
开发紧急档只使本次知识查询返回可恢复的 `resource_saturated`，恢复容量后重新判断，不自动提交关闭空间命令。
失败登记、取消、撤权、清理和结果对账继续可用。单文件、单包、上传、聊天配额及正式卷规格不随策略放宽。
构建已绑定工作进程后不能重新启动。进程停止时，页面保留原诊断；维护者须通过
`build_attempt.cancel.v1` 完成原凭据撤销和候选清理，再创建新构建。尚未领取的操作和后续维护任务仍可沿原引用继续。
检索目录追加、文件发布登记和续租使用同一尝试的数据库锁。单次数据库写自调用开始最多占用 30 秒，
且不越过构建绝对截止；这三种操作也不越过上次心跳的 300 秒失联边界。30 秒是最早续租时间，
并不要求取消正在提交的写入。真正未取得写入回执时仍按结果未知处理。

版本评测从已登录的工作台受理，操作同时保存责任账户和模型配置快照。
`kbctl` 提供操作状态查询和恢复，评测单元执行已受理的任务。

#### 部署期评测准备与验收

安装配置的 `evaluation_required` 明确本次交付是否要求自动评测就绪，缺省为 `false`。
设为 `true` 时，完整 `start` 在启动服务之前检查当前制品校准及独立评测暂存库登记；未就绪拒绝开放入口。
`start --backend-only` 仍可用于候选环境的资料导入、构建和内部验收。该开关不改变知识版本发布条件，
也不把开发质量阈值用于正式查询准入。

部署前先准备受控开发资料、封存知识版本及经逐题核对后确认的 `internal_development` 定义。
正式评测还须先按[独立评测暂存库流程](../../docs/governance/evaluation_postgres_staging.md)完成
数据库安装、空代次发布、知识消费者登记及恢复/容量定时器核验。校准只使用检索能力，校准成功不代表这些依赖已安装。
用于首次业务验收的候选必须是单文档构建，并从文件库拟稿、核对和确认 `version_evaluation` 定义，
定义来源须属于该候选；空间级版本或 `internal_development` 校准定义不能直接用于业务评测。
样本和离线模型可以复用，校准证据只有通过当前制品身份核验才可复用；不能复制旧版本阈值或手填成功记录。
校准选择文件由 root 持有、权限 `0600`，只含 `space_ref`、`knowledge_version_ref`、`dataset_ref`、
`definition_digest` 四个现有引用。不得放入凭据、原文、阈值或外部执行证据。

```bash
"$WORKBENCH_MANAGE" evaluation status
# 当前制品尚未校准时才执行；显式传入新选择始终重新采集和重放。
"$WORKBENCH_MANAGE" evaluation prepare --selection-file /absolute/calibration-selection.json
"$WORKBENCH_MANAGE" start
"$WORKBENCH_MANAGE" evaluation enable
"$WORKBENCH_MANAGE" evaluation status
```

`prepare` 先验证选择文件，再停用本实例评测定时器，通过已安装的唯一绑定探针执行采集、阈值计算和重放，
最后独立回读发布记录。预算来自同一候选，不下载资源、不创建第二套校准实现，也不自动重试失败任务。
准备应尽量在候选切换前完成；失败保留真实原因和已停用状态，修正后沿原管理入口继续。

`enable` 在校准与暂存库只读核验均通过后才受理首次调度并启用 timer，返回 `first_cycle=requested`，不代表业务评测通过。
暂存库未安装、消费者登记漂移或恢复/容量定时器不可用时，命令在服务变更之前拒绝，日志详情显示独立原因。
调度可能领取有独立执行期限的长任务，管理命令不会用短等待把它误报为失败。
必须再通过 `status` 的实际服务、timer、执行时间和退出结果核验首次轮次；已有业务评测任务时，还须核对
原操作及业务结果。没有待评测任务的轮次成功只证明调度链路，不代替回答质量验收。
可选且尚未校准时，日志摘要显示“自动评测待初始化”，详情保留原因，核心服务可正常使用。

首次构建唤醒可能早于两项
Qdrant 前置任务；两项任务正常在途时，构建处理单元返回原操作状态并释放独占控制槽位。撤权及清理义务的身份完整但仍在途时也返回原操作状态；权威进度处于清理阶段时页面提示等待，任务失败、身份不符或证明缺失仍报告错误。任务完成并清理后即时唤醒同一构建操作；root 私有耐久标记由既有删除定时轮次补偿同名启动任务合并造成的遗漏。在途快照经认证 broker 延后当前代次 10 分钟，新完成收据立即生成新代次，终态回读后仅清除已见过的标记代次；不重启已领取的构建尝试。
服务状态检查覆盖文件库的评测准备动作。控制失败只记录固定原因和代码位置。
账户与会话引用使用符合共用身份格式的随机标识；Cookie 与 CSRF 凭据各自生成，不受业务引用语法约束。
知识查询资产由知识安装器生成只读挂载清单，网页安装器直接消费其中的时区、分词器、资料与安装身份读取映射。
查询凭据取自候选配置中后端的 Secret 声明，管理入口另使用既有控制角色凭据。安装器核对来源、格式和权限后，保留原字节并按实际工作台 UID 原子复制，以只读挂载交付；不会向应用交付检索管理凭据。
PostgreSQL 连接的数值地址取自已选择的固定部署端点，固定服务名仍写入连接参数，并在建连后与角色、数据库、端口和服务端状态一并核对。工作台不挂载宿主 `/etc/hosts`；宿主名称文件更新不会改变数据库连接路由，固定端点不可达时按知识环境不可用处理。
清单只列查询必需的只读资源。正式查询不读取开发评测策略；校准记录未发布只限制开发评测。
查询仍按模型资产、部署身份和当前资料授权判断可用性。清单中的资源均执行路径和所有者校验。
工作台入口注入与正式应用相同的 UTC 和 Linux `CLOCK_BOOTTIME` 时钟。
前台消息交接与后台任务执行各自使用所属截止。已受理任务的模型、工具和阅读子任务共享持久根轮预算，
消息受理响应或正文订阅结束不重置该预算，也不取消任务；知识读取使用根轮截止内的有界调用。
任务模型的部署绑定由应用 Settings 编译，生成参数来自受理时保存的快照。知识安装器为评测分别提供非秘密部署配置和受管 Secret，
评测单元将部署绑定与受理快照交给同一 provider builder，复核完整模型配置与资源身份；无认证 provider 使用空凭据文件。
模型凭据与知识查询凭据分别装配。数据库和检索凭据必须非空，
评测启动前及交付时继续核对它们的来源、文件身份和内容。

### 固定 helper 与权限

需要宿主权限的动作只允许调用固定程序：`prepare-import` 验证上传引用并复制不可变包，
`wake-operation` 验证操作种类与引用后唤醒或观察固定服务；`read-preview` 只按空间和摘要批量读取规范正文；
`read-diagnostics` 读取有界安全概况、日志或诊断导出。
网页不能提交 shell、文件路径或任意 systemd 单元。
`read-preview` 核验的是既定 CAS 对象的归属、完整字节、大小与摘要；空间和摘要不是用户读取凭据。
调用辅助程序前后，业务应用都必须检查资料的当前状态和账号权限。即使 root 辅助程序执行成功，应用也不能跳过资料访问检查。
知识库管理服务根据原操作的记录，决定是继续、等待还是拒绝。网页按返回的计划显示操作，只能调用其中明确允许的动作。
主机端的执行程序会独立读取规定的观测数据，不依赖辅助程序客户端或网页作出的业务判断。
这些程序需要 sudo，因此网页服务不设置会阻止它们提权的 `NoNewPrivileges`；HTTPS 服务则启用该限制。
目录所有权、sudoers 和固定参数解析共同限制实际授权范围。
知识持久服务的安装和日常命令见
[交付运维规范](../../docs/knowledge_base/contract/specifications/delivery_and_operations.md#11-固定实施输入)。
网页安装器与知识安装器各自管理其配置和数据。页面按当前账户权限、已安装能力及实际运行状态提供操作；
安装成功不表示资料处理或业务任务已经成功。
导入准备进程自行执行 25 秒截止并清理未发布目录；客户端等待该进程清理并退出后才释放发布租约。
请求断开或通信失败时仍保留这一所有权，不能只终止 sudo 调用方而遗留 root 复制进程。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- [\_\_init\_\_.py](__init__.py) — 安装工作台实例，提供固定的宿主启动和维护入口。
- [admin\_readiness.py](admin_readiness.py) — 以工作台服务身份只读核对首次管理员，供受管启动命令调用。
- [application\_database.py](application_database.py) — 核对工作台安装绑定并按维护用途打开数据库。
- [application\_entry.py](application_entry.py) — 以登记的应用身份和解释器调用固定维护入口。
- [bootstrap\_admin.py](bootstrap_admin.py) — 首次安装后以专用账户创建管理员，凭据先持久保存供宿主管理器交付。
- [database\_channel.py](database_channel.py) — 工作台数据库回环通道的 systemd 生命周期；目标与 HBA 来源由统一端点配置持有。
- [evaluation\_authority.py](evaluation_authority.py) — 隔离工作台为已受理评测读取真实账户；不进入正式应用制品或依赖浏览器 Cookie。
- [evaluation\_control.py](evaluation_control.py) — 固定宿主的工作台评测控制适配器：绑定原操作，读当前账户并保存观察，不调度任务。
- [evaluation\_deployment.py](evaluation_deployment.py) — 部署期通过既有受控探针准备评测；选择文件只声明冻结开发集，不接受阈值或执行证据。
- [evaluation\_preparation\_entry.py](evaluation_preparation_entry.py) — 固定 systemd 单元执行评测拟稿，参数只有原操作引用，安装配置不由调用者选择。
- [evaluation\_readiness.py](evaluation_readiness.py) — 只读核验评测校准与独立暂存库登记，供宿主启动与诊断共用；不启动任务或修改调度。
- [import\_preparation.py](import_preparation.py) — 从原生安装清单确定上传目录、导入组和读取角色，在单次进程中交接资料。
- [install\_linux.py](install_linux.py) — 安装非特权工作台、独立 HTTPS 服务和精确导入准备入口；不接触生产应用服务。
- [install\_source\_layout.py](install_source_layout.py) — 从同一仓库布局快照派生工作台安装的源码检查面与非 wheel 导入根。
- [installation\_inputs.md](installation_inputs.md) — 下面以同一个实例为例，介绍三份安装配置分别需要哪些文件、不同文件的字段如何对应，以及怎样比对校验值。
- [knowledge\_binding.py](knowledge_binding.py) — 停写后切换已准备的同版知识服务，不替换工作台、账户库或已有索引。
- [manage\_linux.py](manage_linux.py) — 工作台的唯一宿主管理 CLI；复用安装记录与服务，不增加实例登记或网页宿主权限。
- [model\_configuration.py](model_configuration.py) — 宿主读取受管环境，应用身份执行本实例的模型配置管理用例。
- [native\_erasure.py](native_erasure.py) — 执行原生工作台的上传、回答清理和独立回读，复用宿主已核实的安装与任务绑定。
- [native\_installation.py](native_installation.py) — 按工作台目录、systemd 单元和文件摘要生成知识维护核验所需的应用绑定。
- [native\_logs.py](native_logs.py) — 流式核对工作台完整保留日志；业务载荷或未知格式会阻止永久清理完成。
- [native\_maintenance.py](native_maintenance.py) — 核对工作台原生服务的进程身份，按已认证的维护动作加载实际执行器。
- [native\_services.py](native_services.py) — 核对原生工作台服务的安装身份与实时进程归属。
- [ocr\_storage.py](ocr_storage.py) — OCR 宿主存储盘点与停机物理退休；复用实例锁、加密账本和 PostgreSQL 清退实现。
- [operation\_authority.py](operation_authority.py) — 固定宿主入口从原账号读取当前身份，并由共享知识核心核对原操作权限上限。
- [operation\_entry.py](operation_entry.py) — root 操作入口只唤醒或观察已登记后台单元，不参与安装。
- [operation\_observation.py](operation_observation.py) — 读取固定后台单元的运行观察和脱敏日志；不替代 PG 的业务裁决。
- [plugin\_management.py](plugin_management.py) — 原生插件管理使用固定安装身份；在线配置与维护切换共享部署路径解析。
- [preview\_io.py](preview_io.py) — 宿主资料读取入口按安装绑定定位空间和材料。
- [runtime\_diagnostics.py](runtime_diagnostics.py) — 从项目 journal 和已安装状态有界读取安全诊断；不参与业务结果裁决或宿主修改。
- [runtime\_settings.py](runtime_settings.py) — 从实例的 Settings 快照装配工作台运行计划。
- [tls\_certificate.py](tls_certificate.py) — 在改变服务前核对 HTTPS 入口证书的 SAN、有效期与可信私钥配对。
- [visual\_backfill.py](visual_backfill.py) — 宿主按空间顺序补建仍缺少视觉内容的当前来源。正常导入回执负责幂等、重试与发布资格。
- [visual\_recognition.py](visual_recognition.py) — 绑定实例的私有识别入口。当前权限、模型进程和知识导入各自由原有服务持有。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->

准备校准时先暂停后续调度，再确认原评测轮次已结束；仍在运行的轮次不会被终止，当前准备明确拒绝，等待原轮次结束后再继续。
