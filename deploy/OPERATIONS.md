# 部署与运维手册

本手册介绍受管部署中的镜像、部署控制、节点和存储配置。使用单机包时，请按[单机手册](quickstart.md)安装工作台、排查运行问题或加密备份数据。

检查受管站点时，先确认站点、进程和存储正常，再按[工作台安装与维护](workbench_host/README.md#安装与日常使用)中的步骤，用普通成员账号选择已发布的智能体并完成一项任务。如果只有某个智能体不能用，请先检查它的[版本与权限](../docs/module_design/agent_management.md)，再判断是否需要排查整个站点。

从完整源码运行 `./lyfk instance` 可以[首次安装和维护工作台](workbench_host/README.md#安装与日常使用)。本手册主要介绍受管容器部署。执行命令前，请先[确认应使用哪条命令，以及它会操作哪个实例](README.md)。

| 场景               | 定位步骤                                                                                                                           |
|--------------------|------------------------------------------------------------------------------------------------------------------------------------|
| 第一次接收制品     | [主机要求](#管理与安装环境) → [标准包核验](#标准包接收与解包)或[源码条件](#源码构建补充条件) → [资产准备](#从零准备与发行资产清单) |
| 同机运行多个实例   | [保护清单](#同机实例保护清单) → [HTTPS 与访问来源](#工作台-https-地址与访问来源) → [模型分卡](#更换模型提供方与服务分卡)           |
| 执行受管部署       | [发布前提和人工确认](#发布流程) → [安装后检查](#5-安装后检查) → [工作台验收](#工作台验收)                                          |
| 服务异常或登录失败 | [只读诊断](#日志诊断与支持包) → [证书与边缘](#证书与边缘诊断) → [支持包](#支持包)                                                  |
| 恢复或凭据维护     | [备份范围](#备份范围) → [同版本恢复](#恢复检查) → [凭据边界](#schema-与凭据维护边界)                                               |

人工运维使用受信源码或已核验标准包中的 `lyfk`。宿主登记完成后，使用绑定到目标实例的命令，默认名为 `lyfk`。控制面人工入口向 `deploy/deploy.py` 传入 `--operator`。机器入口直接运行该脚本，读取规范 JSON 结果和流事件。两者共用 `deploy/cli_catalog.py` 登记的策略，按计划、运行记录、Compose 项目和服务角色定位资源。

<a id="安全与可用性不变量"></a>

## 必须满足的安全与可用性条件

- 首装按前置检查、隔离候选、资格检查、人工确认、持锁复核和首次启用的顺序进行。
  候选使用独立空库，源码构建使用实例专用 Buildx。确认之前不会创建正式数据库或启动正式入口。
- 只允许同一计划继续未完成的安装。发现已有实例、身份不明的资源或冻结输入漂移时，保留现场并停止。
- 启动正式边缘服务前写入提交点。此后发生故障时保全数据和运行对象，修复后继续原安装。
- 入口验收后观察 15 分钟，在第 5 和第 15 分钟核对容器、重启计数、systemd、网络、日志和 TLS 边缘证据。
  验收与观察均通过后才标记 `promoted`。
- 不执行全局 Docker prune，不删除数据卷，不按模糊名称操作对象，不触碰其他项目。
- 部署镜像 tag 绑定稳定实例身份；相同提交的不同实例可复用底层镜像层，但清理各自 tag 不会移除
  另一实例的镜像引用。
- CLI、journal 和支持包均遵循各自的机器合同与容量边界；诊断事件只登记所属合同允许的排障字段。
  endpoint、CIDR、路径和对象标识按各自产生端的用途记录，中央输出边界替换 Secret、token、认证
  Header、Cookie、密码和私钥等凭据；凭据脱敏不授予业务正文或任意对象的记录权限。
- 应用制品版本以 `release/current.json` 的 `release_version` 为唯一维护来源；`pyproject.toml` 是同步器生成的
  包元数据投影。源码输入以完整 Git 提交及跟踪文件摘要识别；标准包另行固定包描述、载荷和部署快照摘要，
  保留原 Git 提交与源码树身份。

## 宿主前置条件

### 管理与安装环境

标准容器包支持 Linux/amd64。版本查询和静态部署清单只读取管理材料；Docker、GPU、数据库及模型
是否可用按实际安装、运行或观察动作核验，不作为静态导出的前提。Windows 仅使用已有的本地开发和
离线资源准备能力，不执行 Linux 容器部署与 systemd 安装。

- Linux root 用户持有无链接、不可被组或其他用户写入的源码或标准包目录及 release 材料。
- 源码入口要求 `.python-version` 声明的精确 managed Python 和 `uv` 已安装；`uv` 只负责定位，
  不下载解释器、不创建环境、不同步项目依赖。标准包入口直接使用包内锁定的管理 Python，安装入口绑定
  最终 release 中的解释器。宿主控制面可以在纯标准库解释器中导入；包管理不要求 Git 检出、全局
  Python/uv、Node 或开发依赖。
- 容器安装与运行要求 Docker Engine 和 Compose 可用；GPU 驱动及 Container Toolkit 只在所选功能
  需要 GPU 时核验。标准包消费已声明的镜像原件，不创建 Buildx 构建器。
- 活动 release 冻结的 Profile、Secret、TLS、实例根和正式共享网络仍可读取，内容不写入仓库。
- TLS 根包含 root 持有、`0400` 的 `lyraflockEdgePublicIdentity/v2` 文档。它只登记工作台 HTTPS 站点使用的
  IPv4 集合，不包含宿主绑定端口，也不得从宿主网卡、SSH 地址或当前证书反向猜测。

### 标准包接收与解包

首次接收使用宿主的 shell、GNU tar、gzip 和 SHA-256 工具，不依赖尚未核验的包内程序。
从同一受信产品发行取得固定 `index.json`，按其中的版本、平台、运行形态和模块选择包归档，
并读取该归档条目的 SHA-256。包名和摘要取自该索引，不从文件名猜测版本或使用其它发行的摘要。
索引和归档先放在无链接、仅 root 可写的受控目录中，从摘要核验到解包结束保持原件不被替换或改写。
`PACKAGE_ROOT` 必须是受控父目录下尚不存在的绝对路径；在 Linux root 会话中执行：

```bash
read -r -p '标准包归档绝对路径：' PACKAGE_ARCHIVE
read -r -p '产品索引登记的归档 SHA-256：' PACKAGE_SHA256
read -r -p '新的解包目录绝对路径：' PACKAGE_ROOT
(
  set -eu
  archive_digest=$(sha256sum < "$PACKAGE_ARCHIVE")
  test "${archive_digest%% *}" = "$PACKAGE_SHA256"
  umask 077
  mkdir -- "$PACKAGE_ROOT"
  tar -xzf "$PACKAGE_ARCHIVE" -C "$PACKAGE_ROOT" --no-same-owner --same-permissions
)
```

摘要匹配且解包完成后，包内 `deploy/package.json` 提供实际管理解释器与资源需求的固定位置；
`lyfk` 直接绑定该解释器。首次准备、完整 env 导入和稳定目录续作见[人工部署](#1-人工部署)。

### 源码构建补充条件

- 源码构建要求供应链锁声明的 Buildx 版本；BuildKit 使用锁内完整 digest。Engine
  配置 registry mirror 时，控制面只接受无凭据、无查询参数且位于 registry 根的 HTTPS URL，并将其
  顺序投影到专用 builder；未配置时使用明确的空投影。操作者无需预置或维护另一份 BuildKit 配置。
- Buildx 使用项目独立入口：在当前源码根执行
  `python -P -S -B -m scripts.operations.container.install_buildx --asset-root <离线资产根>`，并显式设置
  `PYTHONPATH=<源码根>/src:<源码根>`。安装器要求 Linux root，按供应链摘要核验官方原始字节后放入
  `/opt/lyraflock-deployment-tools/buildx/<sha256>/cli-plugins/docker-buildx`；不改写宿主全局插件。
  每个执行 UID 使用该摘要目录下独立的 `clients/<uid>`，插件和客户端父目录由 root 独占，客户端目录
  为 `0700`、配置为 `0600`。安装器默认准备 root 客户端；为其他身份安装时可指定 `--client-uid` 和 `--client-gid`。
  控制面每次调用 Buildx 都只读复核原件、权限及配置，并通过 Docker `--config` 绑定该客户端；
  缺失或漂移立即失败，不回退宿主插件，也不自动修复。Buildx 可写状态只落在对应客户端内，离线资产根保持不变。
- BuildKit 网络核验要求宿主的 iproute2 `ip` 与 util-linux `nsenter` 位于策略登记的受信控制路径。
  控制面用宿主 `ip` 读取真实路由指标；容器查询只进入已核验的网络命名空间，不切换 mount namespace。
  宿主与容器均须采用默认 IPv4 路由规则及唯一默认路由；策略路由、多默认出口或 multipath 不自动推断。
  宿主所选默认路由与出口链路共同给出本地 MTU 上限；这不证明非默认目的地、IPv6 或远端路径 MTU。
- 专用 BuildKit 容器的默认出口高于该宿主上限时，candidate 使用锁定镜像的 BusyBox 仅降低本容器
  出口接口 MTU，保留已有更低限制。高于目标的显式路由 MTU 不能由降低接口替代，目标低于 IPv6
  最小链路 MTU 也不自动调整，两者均停止候选。worker bridge 大于容器有效默认出口 MTU 时，只补
  一条首位、当前出口的规范 TCPMSS clamp；陈旧、近似、重复或顺序漂移均停止候选。
  status/doctor/readiness 只读核验，不修改接口或规则。
  每个候选镜像阶段在复用 journal image ID 或本地精确 tag 前先核验一次该容器身份与 MTU 规则；同一阶段的复用或
  实际 build 共享该结果，不能因无需执行 build 而跳过收敛，也不跨阶段复用可能陈旧的身份判断。
  动作后核对原网络命名空间、路由、接口及完整规则快照；失败仅对可唯一归因的差分反序恢复。
  `BUILDKIT_NESTED_MTU_ROLLBACK_UNKNOWN` 表示无法证明恢复，应停止构建并人工核对该容器出口 MTU
  与 mangle `FORWARD`，不得继续自动修改。成功的链路与规则设置随该 builder 容器 netns 保留；
  移除容器会同时移除这些设置，后续 candidate 在新容器 bootstrap 后重新按同一合同收敛。
- 基础镜像通过 `assets prepare --module backend/components` 准备原锁 OCI 输入。构建核验 index、平台
  manifest、config 与全部层后，以本地 OCI context 绑定原不可变镜像引用，不依赖远端 Registry 解析。
- PostgreSQL 驱动属于项目的核心依赖。`backend/build` 在资产 catalog 中另选 `knowledge-base-import-build`
  extra，为正式查询提供 tokenizer 及其 Python 传递依赖，并按 backend 的 musl 平台取锁定 wheel。
  Dockerfile 的导出选项由同一选择核验；backend 与 operations 共享这份运行依赖层。
- Gateway 通过 `assets prepare --module backend/gateway-build` 准备原锁 Go 模块缓存，构建所有者核验后
  以 `source-dependencies` named context 只读挂载；`GOPROXY=file:///source-input/cache/download`
  读取精确版本的原模块与元数据。保留 Go 编译缓存，展开模块由本次已锁输入形成，不依赖旧 BuildKit 模块树。
  中央构建入口为 Gateway 固定传入 `--network none`，校验和证明缺件也不能隐式联网；不提供覆盖开关。
  `assets prepare` 只导入或拉取已锁定快照，不会生成缺失的 Go 清单。已有原件可用
  `--source-group backend/gateway-build=<SNAPSHOT_ROOT>` 导入；若原件不可恢复，须按
  [供应链快照更新流程](../release/README.md#go-模块缓存的锁定与保存)重新制备、验证并锁定输入。
  `GO_MODULE_PROXY_URL` 仅供制备原始缓存的联网构建使用，正式部署保持该字段为空。
  默认 `GOSUMDB` 使用 `sum.golang.org` 官方公钥和本地文件地址
  `file:///source-input/cache/download/sumdb/sum.golang.org`；校验材料必须完整，不能以关闭校验替代补件。
  构建先认证锁定 Caddy 模块，再由 Go 定位原源码，复制官方 `cmd/caddy/main.go` 入口。
  当前项目的 `deploy/gateway/go.mod/go.sum` 冻结包含安全修复的实际依赖图，并核对 Caddy 版本与
  供应链选择相等，再以 `-mod=readonly` 编译。缺件或图变化立即失败；二进制保留真实 Caddy 版本身份。

### 从零准备与发行资产清单

维护者从源码制备发行物时，先固定干净源码提交 `S`，再按实际用途选择资产；标准包消费者使用随包冻结
需求及同一产品发行索引。普通依赖可复用与当前锁定输入相符的
既有发行；项目镜像及其构建上下文必须精确对应 `S`。下表中的版本及摘要读取同一提交的
[资产 catalog](../scripts/assets/catalog.toml)、[供应链锁](../release/supply-chain.lock.json)、
[知识库候选锁](../docs/knowledge_base/contract/candidate-lock.json)及其
[摘要清单](../docs/knowledge_base/contract/SHA256SUMS.txt)，不从既有宿主反填期望值。
`input-id` 和组目录由 `scripts.assets status` 返回；禁止用“最新目录”或排序结果替代身份选择。
下方完整发行示例包含双平台验证工具、Linux `backend/gateway-build` 及三份平台无关的 ClamAV 原锁
特征库；实际范围以所选用途及 Release `index.json` 的平台、模块和输入身份集合为准。组内 OCI 子 manifest 与原件都属于
必需闭包。模型、知识库大型组件和实例私有输入按下表另行准备，不因 Release 存在就视为齐备。

| 输入与平台                                                  | 固定身份、来源与准备入口                                                                                                                                                                                                                                     | 目标位置与校验                                                                                                                                                                                                   | 示例发行覆盖                                 |
|-------------------------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|----------------------------------------------|
| 源码，双平台                                                | `git clone` 本仓库后 `git checkout --detach "$S"`；tag 必须解析为同一完整 SHA                                                                                                                                                                                | 独立源码根；`git rev-parse HEAD`、干净状态及 tag 指向                                                                                                                                                            | tag 绑定源码；源码不作为 GHCR 依赖组重复上传 |
| Linux 宿主工具                                              | 运维提供已批准的 OS 包清单，固定发行版、架构、每个包的完整版本及摘要；来源为发行版、Docker 和 NVIDIA 官方仓库。容器部署需要 systemd、iproute2、iptables、sudo、Docker Engine 和 Compose；Git 用于源码制备或构建，GPU 驱动及 Container Toolkit 按所选功能准备 | 宿主受信系统目录；按包管理器签名和摘要验证，记录 `docker version`、`docker compose version`；GPU 功能另记录 `nvidia-smi`、`nvidia-ctk --version`。Compose 与发布工具链身份相等；GPU 驱动与所选模型镜像 CUDA 兼容 | 否；由宿主维护方提供安装介质及包清单         |
| Python、uv、Node、npm、PowerShell、ORAS，双平台             | `toolchain/*`；版本读取发布身份和 `tool_archives`，下载 URL、大小、摘要读取原锁；下方发行消费命令取得                                                                                                                                                        | `<ASSET_ROOT>/<platform>/toolchain/<tool>/<input-id>`；`assets exec` 核验原归档和展开入口，不借用宿主 PATH 中的 PowerShell 或 ORAS                                                                               | 是；含 packaging、uv-build 闭包              |
| Buildx／BuildKit，Linux amd64                               | `toolchain/buildx`、`backend/components`；`deployment_tools` 固定二进制摘要和 BuildKit 镜像 digest                                                                                                                                                           | 资产根和本实例专用 builder；核对二进制、原 OCI 闭包与实际 builder 镜像                                                                                                                                           | 是                                           |
| 后端开发，双平台                                            | `backend/development` 按 `uv.lock` 与资产目录选择开发依赖                                                                                                                                                                                                    | 原始 wheel 及锁定工具。完整本地验证按摘要离线安装                                                                                                                                                                | 是                                           |
| 后端构建、运行及基础镜像，Linux amd64                       | `backend/build`、`backend/build-system`、`backend/runtime`、`backend/components`；供应链中的 Python、uv、Go、Alpine、应用 PostgreSQL 和 BuildKit 原 OCI                                                                                                      | 对应资产组；逐项校验 index、平台 manifest、config、layer 与依赖摘要，再由 candidate 构建 backend／operations／gateway                                                                                            | 是；不包含预先构建的应用实例镜像             |
| Gateway Go 原件，Linux amd64                                | `backend/gateway-build`；`native_tools.caddy` 的完整快照，发行消费或 `--source-group` 导入                                                                                                                                                                   | 组内 `go-cache-manifest.json`、`source/`、`cache/download/`；原锁、Go 官方 sumdb、空模块和编译缓存下禁网构建共同验收                                                                                             | 是                                           |
| 前端，双平台                                                | `frontend/workbench` 和该模块的 npm 锁；经 `assets exec` 调用 `npm ci --offline`、`npm run build`                                                                                                                                                            | 独立证据根的前端输出及静态文件清单；同一 S 的前端行为测试与实际资源回读                                                                                                                                          | 是，发布构建输入；成品由当前 S 构建          |
| 应用 PostgreSQL，Linux amd64                                | `container_images.application_postgres`；从 `backend/components` 原 OCI 取得，不要求空宿主能够访问锁中本地 registry 地址                                                                                                                                     | 独立实例 PGDATA、职责 Secret 与存储代次；完整镜像摘要、数据库身份、角色权限、真实备份和恢复                                                                                                                      | 是，含完整镜像输入；不含数据库内容或口令     |
| 知识库 PostgreSQL、Qdrant、TEI、ClamAV、Restic，Linux amd64 | 候选锁 `components` 各角色的固定镜像及平台 manifest；`knowledge-base/components --allow-download` 或经过原锁核验的 `--source-asset-root`                                                                                                                     | 资产组与知识安装记录映射的独立实例目录；原 OCI 闭包、组件版本和安装预检                                                                                                                                          | 否；按原锁补齐                               |
| 知识任务与 Docling 项目镜像，Linux amd64                    | `knowledge-base/import-build`、`knowledge-base/docling`、`knowledge-base/build-components` 和模型输入；用下方上下文生成器及源码 Dockerfile 构建                                                                                                              | 仓库外完整 context、`build-input-manifest.json`、两份镜像验证记录及 OCI layout；源码必须精确为 S                                                                                                                 | 否；由部署维护方构建，不能重标旧 S 镜像      |
| 嵌入、解析模型，平台无关                                    | `knowledge-base/models`；候选锁中的固定 repository、revision 和逐文件快照；`prepare --allow-download` 或同摘要来源导入                                                                                                                                       | `shared/noarch/models/<model>/<input-id>`，安装器只读映射到本实例模型目录；逐文件大小、SHA 与 tokenizer 身份检查                                                                                                 | 否；保持现有模型快照来源                     |
| ClamAV 特征库，平台无关                                     | `knowledge-base/clamav-signatures`；从本次 Release 取得供应链锁内三份固定 CVD，不依赖 CDN 的滚动地址                                                                                                                                                         | `shared/noarch/signatures/clamav/<文件名>/<input-id>`；大小、SHA-256、锁定版本和内嵌官方签名均须通过校验                                                                                                         | 是；三份原件分别作为独立资产组               |
| 生成与重排模型服务，Linux amd64／GPU                        | 模型维护方交付镜像原 manifest、固定权重 revision、逐文件快照、模板摘要及启动参数；按下方独立模型取得路径准备                                                                                                                                                 | 独立模型根、只读权重挂载及指定 GPU UUID；镜像／文件摘要、tokenize、原生工具轮次、SSE 和重排冒烟                                                                                                                  | 否；不默认上传大模型                         |
| 证书、密钥、备份存储与业务资料，实例私有                    | PKI／安全／数据责任方提供 SAN、调用源 IPv4、CA、有效期、SFTP 主机指纹、目录和授权；用边缘安全入口与知识安装输入登记                                                                                                                                          | `TLS_ROOT`、`SECRETS_ROOT`、Profile、知识安装配置指定位置；权限、证书链、Secret 结构、资料许可及恢复回读验证                                                                                                     | 否；实际秘密和业务资料不进入 Git 或附件      |

Linux 宿主的包清单是实例输入，不能只写包名让安装时选择浮动版本。联网准备机按批准清单逐项执行
`apt-get download '<package>=<exact-version>'`，连同传递包、仓库签名与 SHA 清单交付；离线宿主先
`sha256sum --check` 再由包管理器安装。目标发行版不同则由宿主维护方提供对应原生包及签名检查命令，
不得复用另一发行版的驱动。宿主清单及模型清单放在仓库外的本次验收材料中。

完整发行准备与消费共用同一模块集合。下面示例在源码根运行，`S` 是本次完整 40 位提交，`ASSET_ROOT`
为新建或已核验的持久资产根。默认产品 Release 由该提交的 `release/current.json` 选择，所选发行
不匹配时停止；显式 `--release` 同样只接受规范产品标签，不自动回退：

```bash
S="$(git rev-parse HEAD)"
: "${ASSET_ROOT:?设置资产根绝对路径}"
python -B -m scripts.assets prepare --asset-root "$ASSET_ROOT" \
  --platform windows/amd64 --platform linux/amd64 \
  --module backend/development \
  --module frontend/workbench --module toolchain/powershell --module toolchain/oras \
  --module knowledge-base/clamav-signatures \
  --module linux/amd64:backend/build --module linux/amd64:backend/runtime \
  --module linux/amd64:backend/components --module linux/amd64:backend/gateway-build \
  --module linux/amd64:toolchain/buildx --online
```

如果只需要当前平台的文件，请去掉另一平台及其专用项。产品发布前，维护者应针对同一份清单，用
`--allow-download` 补原始缺件，并用 `--source-asset-root` 从经核验的持久资产根导入 Gateway 快照和三份
原锁 CVD；不得把原始下载模式与 `--online` 混用。ClamAV CDN 的同名地址会更新，不能作为历史锁定版本的
可复现来源；下载结果与锁不符时必须保留原锁，并恢复已经验签的原件，不用新版文件替换或修改期望摘要。
随后按[产品发行流程](../release/README.md)构建标准包，以同一完整参数集合执行 `publish --dry-run`
和 `publish`。发布器先冻结输入与草稿意图，再上传、回读 OCI 内容和附件，最后确认产品 Release。
已正式发布的同身份仅接受完整只读复核；内容冲突停止，不追加或替换附件。产品版本只由
`release/current.json` 声明，tag、包名和产品 Package 标签均由它派生。

知识库未分发的大资产在联网准备阶段显式补齐；某项固定原件不能从上游取得时，使用保存原件的
`--source-asset-root` 或 `--source-group`，不跳过该项。`status` 返回的当前组路径用于填充后续变量：

```bash
python -B -m scripts.assets prepare --asset-root "$ASSET_ROOT" --platform linux/amd64 \
  --module knowledge-base/import-build --module knowledge-base/docling \
  --module knowledge-base/build-components --module knowledge-base/components \
  --module knowledge-base/system-packages \
  --module knowledge-base/models --allow-download

python -B -m scripts.assets exec --asset-root "$ASSET_ROOT" --module knowledge-base/import-build -- \
  python -B -m scripts.knowledge_base.generate_import_image_build_context \
  --source-root "$SOURCE_ROOT" --output-root "$BUILD_ROOT" \
  --candidate-lock "$SOURCE_ROOT/docs/knowledge_base/contract/candidate-lock.json" \
  --version-manifest "$SOURCE_ROOT/docs/knowledge_base/contract/SHA256SUMS.txt" \
  --project-dependency-wheelhouse "$PROJECT_WHEELS" --docling-wheelhouse "$DOCLING_WHEELS" \
  --docling-model-root "$DOCLING_MODELS" --component-oci-root "$BUILD_COMPONENTS" \
  --system-package-root "$SYSTEM_PACKAGES" \
  --uv-binary "$LOCKED_UV"
```

`SOURCE_ROOT` 是 S 的干净检出，`BUILD_ROOT` 必须为仓库外新目录；其余路径分别取本次 status 中的
用途目录和资产执行器的锁定 uv。生成器执行两次核心 wheel 构建并比对字节，形成完整上下文。
以该上下文内 `deploy/knowledge_base/Dockerfile.project-service` 和 `Dockerfile.docling-worker`
执行 `docker buildx build --platform linux/amd64 --network none --file <Dockerfile> <context>`，
基础镜像通过 `--build-context '<原锁镜像引用>=oci-layout://<对应组内 OCI 目录>'` 绑定，
用 `--output type=oci,dest=<本次镜像归档>` 保存完整 OCI。解包后的两份 layout 和实际镜像 inspect
交给 `scripts.knowledge_base.generate_import_image_build_verification_records --help` 所列的必填参数，
生成原生验证记录，再以 `assets prepare --module knowledge-base/project-service --module
knowledge-base/docling-worker --build-context "$BUILD_ROOT" --source-group <模块>=<OCI目录>` 导入。
完整上下文、构建记录与实际镜像必须共同校验；项目输入或 S 变化时重新构建。

生成／重排服务不属于知识嵌入模型快照。vLLM 路径使用原生 `vllm_chat_http_v1`；重建时先从模型
维护方交付的清单取得精确 `repository@sha256:...` 镜像，以 `docker pull` 后 `docker image inspect`
核对 manifest；自定义层必须附 Dockerfile、依赖原件摘要和原构建记录，不能只交付宿主本地 image ID。
权重由 `huggingface_hub.snapshot_download(repo_id=..., revision=<完整提交>, local_dir=...)` 从
清单指定来源取得，再按清单逐文件核验。生成与重排模型由各实例明确选择；交付清单须固定模型来源、
完整 revision、所有文件的大小与摘要、模板原件和启动参数，并附真实冒烟结果。清单与自定义镜像重建
材料齐备、能够在独立环境复验后，才完成从零准备。

准备完成后，任务资产清单中的 `project_build_context` 指向 `"$BUILD_ROOT/context"`，
`KnowledgeInstallation.project_build_manifest` 指向 `"$BUILD_ROOT/build-input-manifest.json"`。
知识安装的首装、更新和静态预检均须显式提供任务资产清单，用于选定项目 wheel 与离线依赖。
使用锁定 Python 调用 `python -B scripts/install_knowledge_linux.py --config "$KNOWLEDGE_CONFIG"
--task-assets "$TASK_ASSETS" --preflight-static`；通过后以相同参数去掉 `--preflight-static`
完成独立实例安装。知识安装两阶段均从任务资产清单选择候选 wheel，不接受仅供工作台静态预检的
`--candidate-build-context`。知识静态预检会在本实例版本执行根准备并清理临时解释器环境，
不会启动服务或发布知识数据。随后按本手册导入新 Profile，通过 `release plan`、candidate
和该实例的发布入口初始化应用；不得指定现网部署根、数据库或系统入口名。

从零演练记录空资产目录、源码 `S` 和所选用途的输入与内容身份；消费发行时重验原锁，使用 ClamAV 或
Gateway 时分别核验 CVD 签名或空缓存禁网构建。安装后核对独立数据库、健康检查及基本请求链，工作台还需
核对实际前端成品。源码验证范围见[测试说明](../tests/README.md#本地完整准出及证据)，资产发行规则见
[私有分发](../scripts/README.md#离线资产准备与私有分发)。失败时保留恢复材料及证据。

### Operator 安装与静止前提

首次使用时确认入口可执行：

```bash
chmod 0755 lyfk
read -r -p '首次安装 Profile 绝对路径：' PROFILE_PATH
./lyfk status --profile "$PROFILE_PATH"
```

edge install 成功后会在 `<DEPLOYMENT_ROOT>/bin/<DEPLOY_COMMAND_NAME>` 和
`/usr/local/bin/<DEPLOY_COMMAND_NAME>` 发布同一薄入口，默认名称为 `lyfk`。日常运维使用本实例的名称；
源码入口查询部署实例时，显式提供该命令支持的 `--profile` 或 `--deployment-root`，不从宿主单例指针或
当前目录推断实例。
源码 `tools validate` 未选目标时只验证软件定义。模型和插件管理、工具验证和状态查询、网络查询通过
`--runtime-root` 显式选择本机应用，该参数不能与部署实例参数并用。相对路径以调用时的工作目录为基准，解析后固定为绝对运行根。
实例策略登记 release 内的 `deploy/deploy.py` 命令模块和宿主目标。安装器核验模块的 release 归属及精确
发布 Python 编译结果，再生成固定部署根的 Python 薄转发器。安装前还会用有界、无副作用的版本化探针
实际构建 Operator 命令 catalog，
拒绝只有语法却没有 `--operator` 语义的模块。转发器通过固定 `/bin/sh` 启动精确解释器的隔离模式，再通过
`execve` 和固定 Python 环境执行 `deploy.py --operator`，不依赖调用者 `PATH`、用户 site 或调用者 Python
变量，不重复调用 `uv`，也不通过 edge runtime 绕到第二个 Python 入口。事务先发布 runtime、策略、
release 指针和 unit，最后才发布稳定入口，避免公开命令先于其依赖材料可见。

每个 edge unit 的 `systemctl is-active` 必须以正退出码结束，且状态精确为 `inactive`、`failed` 或
`unknown`。其他结果会在创建目录前阻止安装。安装器只接受本计划的模板、策略、解释器和实例绑定。
所有目标空闲时，逐项独占创建文件，任何并发占用都会阻断写入。发现完整且一致的同一套材料时只复核，
发现部分文件、外来指针或内容漂移时保留现场并停止。处理失败时，只清理本次确实创建的文件。

### 同机实例与快速查询

operations 镜像按模板职责保留容器侧静态校验材料，宿主实例策略和拓扑分别冻结在 release 内。
运行配置预检必须提供 release 冻结的实例绑定及 plan 中的绑定摘要，据此读取正式拓扑和镜像所属实例，
并核验服务与运行网络的唯一归属。运行网络由本实例创建，知识查询连接单独核验受控网络的精确身份。
候选子网由同一计划单独传入。容器文件闭集
使用 Dockerfile 登记的模板路径，不能用宿主投影文件路径代替，也不从实际 Compose 输出反推期望拓扑。

同机新实例必须使用独立部署根、存储根、命令名、宿主端口及未占用的正式 `/24` 私有子网。
`profile-import --command-name` 与 `--network-cidr` 写入 Profile v4；默认 `lyfk` 被占用时，在构建和服务
变更之前拒绝，不自动改名。先用 `./lyfk entry show --profile "$PROFILE_PATH" --name lyfk` 查询占用，
选择明确的空闲名称后再部署。输出的 `free/owned/other_instance/unknown` 分别表示空闲、原安装可证明属于
本实例、其他实例和归属不明；未知入口不能被覆盖。机器 `entry-show` 不暴露宿主路径。

已安装入口固定自身部署根，不能用另一根的 Profile、plan 或重复目标参数重定向。实例身份与命令名和 release
无关；改名在同一部署事务中完成，先发布验证新名，再回收原安装可证明拥有的旧名。不要手工搬动部署根。
活动查询及备份操作中的 `--profile` 只选择部署根，实际数据、Secret 和 TLS 路径读取活动 release 的冻结
Profile。需要发布新配置时使用 `deploy --profile`，不能通过查询参数临时替换已运行实例的数据路径。
显式部署请求直接使用传入 Profile 的配置；省略时沿用活动配置。`INSTANCE_BINDING_DRIFT` 表示该 release 的冻结
Profile、实例绑定或投影材料无法相互证明，应恢复原始材料，不要删除绑定以尝试退回默认策略。
实例部署只修改本实例已登记的入口、控制材料和 ACL/MSS 规则，其他实例的资源保留。ACL 仅允许完整核验、
公开绑定不冲突的实例链排在本实例前；MSS 前序只接受子网不重叠的精确规则。
具体归属见[部署控制面契约](GOVERNANCE.md#实例归属)。知识库正式和候选查询槽各自唯一，占用时拒绝新消费者。
工作台与正式容器可使用同一提交的核心制品，但须选择各自的知识安装记录。查询绑定 schema 3 同时冻结安装级网络计划、逻辑网络角色和实际网络身份；
数据库、密钥、资料根、端点和应用生命周期属于各自实例，不同步工作台资料到正式环境。
知识实例的首装与资源映射见[安装身份](../docs/knowledge_base/contract/specifications/delivery_and_operations.md#installation-identity)。

`status` 默认完整采集状态，预算为 60 秒。`status --quick` 的预算为 5 秒，采集活动归属、登记、backend 运行与健康、gateway 运行、systemd 和活动存储绑定，全程无需启动临时容器。
快速结果将证书、备份、磁盘、安装材料、共享网络、ACL 和 BuildKit 列为未采集。预算约束组件采集和外部命令，CLI 进程的总耗时可能更长。
超时或未完成项标为未知或未采集。需要诊断整体服务健康时，使用 `doctor` 获取分级结果。
快速文档的 `checks.systemd` 与完整状态共用 `expected/units/compliant` 结构。容器查询不可得时标记
`not_collected`，整体为 `partial`；存储活动代次或完整物理路径与 release 不一致时报告绑定漂移。
两种 status 成功返回文档时退出码均为 0；是否健康须读取检查结果。

`lyfk network show` 展示所选实例的入口、模型、插件/MCP、数据库、知识库关联服务和
已登记备份网络配置。未安装入口时使用 `./lyfk network show --profile "$PROFILE_PATH"`；已有本地
运行根可用 `./lyfk network show --runtime-root /absolute/application-root`。机器入口按[解释器定位规则](#可执行文件信任链)运行
`"$DEPLOY_PYTHON" -B "$RELEASE_ROOT/deploy/deploy.py" network-show --deployment-root /absolute/deployment-root`，不增加输出格式开关。
Windows 的本地运行与配置查询分别使用 [run.ps1](windows_local/run.ps1) 和
[show_config.ps1](windows_local/show_config.ps1)。

人工视图完整展示公开地址、端口、来源 CIDR、出站限制、超时、TLS/SSH 校验及材料位置；密码、Bearer、Token
和私钥正文不输出。`sources` 区分配置来源，`verification` 说明哪些事实已核对：容器创建环境一致并不证明
进程已加载当前文件。插件的 `deployment_revision` 是部署声明摘要；`runtime_revision_matches` 仅表示
同次运行状态的期望修订与活动修订一致、资源就绪且没有待处理转换，不证明部署文件已重新载入。
`registered_ingress` 与容器网络信息分开呈现，便于
比较登记监听和实际端口绑定。
`registered_source` 定位登记输入，实际文件和挂载单独保留；缺失创建变量、挂载换绑会显示差异。网关
证书摘要关联 Caddy 实际引用的公开文件；仅有登记材料时标注 `registered_file_only`。未登记的 HTTPS 开关
显示未知，已确认目标继续展示。组件采集失败不会消失，插件未登记与通道不可用分别标注。

该查询共用 5 秒采集预算，不进行 DNS、TCP、TLS 握手或业务请求。停机、镜像辅助入口缺失、材料不可读或超时
时返回可确认部分和未知原因，成功形成文档仍退出 0；身份冲突和活动 release 切换明确失败。公开证书摘要
只证明读取的文件内容。信任链、证书名称和实际握手需从获准客户端另行验证。

`history --limit` 指定最多返回条数，人工入口与机器接口展示同一结果集。全部登记历史先参与审计，再按
更新时间排序并截取结果；查询期间索引漂移会使查询失败。status 与 history 还会在采集前后复核活动指针；
`ACTIVE_RELEASE_CHANGED_DURING_QUERY` 表示活动目标已切换，应重新查询，无需因此重启服务。

### 宿主命令环境

控制面随后从当前 release 已校验的 `runtime-policy.json` 生成宿主命令环境。Docker、Git、`ip`、
`systemctl`、`systemd-analyze`、`iptables*` 和流式 `docker logs` 均只收到策略
`systemd.control_path`、`LANG=C.UTF-8` 与
`LC_ALL=C.UTF-8`，并显式冻结 `DOCKER_CONTEXT=default`；不继承调用终端的 `DOCKER_HOST`、
`DOCKER_CONFIG`、代理、Python 路径或其他变量，调用者的 `DOCKER_CONTEXT` 也会被覆盖。
Git 原语另固定 `GIT_CONFIG_NOSYSTEM=1` 与 `GIT_CONFIG_GLOBAL=/dev/null`，仅消费本次检出的受信配置。
`CURRENT_PYTHON` 原语固定使用控制面解释器，可接收控制面显式提供的完整隔离环境；其他外部原语尝试
覆盖环境会在启动前失败关闭。

### 可执行文件信任链

进入任何宿主 subprocess 前，每个 PATH 目录及全部祖先必须是 root 所有、
无链接且不可由 group/other 写入。实际 executable 严格从 PATH 首个已存在候选开始解析；root 管理的
alternatives 链及 merged-/usr 目录别名可以使用，但每一级链接必须由 root 所有，每个实际目录必须由
root 独占且不可由 group/other 写入，最终规范可执行普通文件仍必须回到同一登记 PATH 闭集后才以绝对
入口路径启动；该入口保留多调用程序的 applet 名称，最终物理文件只作为信任证明。该规则只允许受控
候选的目标链穿过目录别名，不允许策略 PATH 条目本身使用链接，也不会在
首个不受信候选失败后回退到后续目录。
任一级证明失败统一报告 `CONTROL_EXECUTABLE_UNTRUSTED`，且不启动外部进程。人工错误视图另列首个
无法证明的真实目录、链接入口或可执行文件路径；机器诊断仍保持稳定字段和值，不包含该
本机位置。宿主工具名称只来自共享闭集，最终有界进程边界自行完成解析，不接收上层提供的绝对路径；
`CURRENT_PYTHON` 不消费该 PATH。安装器在既有父链通过
相同证明后才逐级建立缺失目录，并立即复核新目录。

源码入口 `lyfk` 根据自身文件位置解析 release 根，不依赖调用者当前目录，并在解释器缺失时
显示 `.python-version` 真实位置和所需精确版本后失败关闭。标准包 `lyfk` 直接使用包内登记的管理解释器；
已安装入口复用安装器验证的绑定。这些入口均以 Python `-B` 模式运行，机器入口也会在导入仓库模块前
禁止字节码落盘，因此只读运维不会向严格文件闭包的 release 写入 `__pycache__`。

直接调用机器接口时，`RELEASE_ROOT` 和 `DEPLOY_PYTHON` 必须绑定同一受信材料。标准包按已核验的
`deploy/package.json` 中 `management.python` 相对包根定位解释器；已有准备记录则使用回执的
`locations.package_root` 与 `locations.python`。从源码直接调用机器接口时，先核对 `RELEASE_ROOT` 为
该源码根的绝对路径；读取其中 `.python-version` 的单行三段版本号，去掉行结束符，将版本号作为
`uv python find --managed-python --no-project --no-python-downloads <精确版本>` 的显式参数。
仅在定位成功后将返回的绝对路径用作 `DEPLOY_PYTHON`，不回退到当前目录的虚拟环境或系统 Python。
日常人工命令直接调用 `lyfk`，无需手工定位解释器。

候选和正式安装均核对冻结材料的完整性。程序目录不得混入字节码缓存、额外文件或未登记的链接。

## 日常命令

人工运维使用宿主 `lyfk` 或源码入口 `lyfk` 查看中文结果。自动化调用
`deploy/deploy.py` 时，最终结果和流事件以规范 JSON 写入 stdout，预览、提示、进度和诊断写入 stderr。
可用参数、权限和调用示例见[命令参考](../docs/governance/operator_cli/command-reference.md)，
退出码和失败处理见[CLI 架构](../docs/governance/operator_cli/architecture.md)。

稳定失败的机器文档使用 `schema/status/issues` 外层；`issues` 中每条诊断仅包含登记的
`code`、`key`、`reason` 和 `remediation`。人工错误视图可在其后列出
同一次失败关闭检查得到的真实文件、目录或可执行文件位置，便于直接修复；这些位置不进入机器文档，
也不会由异常正文、原始 PATH、文件内容、未经解析的链接文本或外部命令输出反向猜测。

出现 `RESULT_EMISSION_FAILED` 时，原命令已形成结果，变更可能已经完成。先修复结果输出，再通过
`lyfk status` 或 `lyfk history` 核对当前实例；不要仅因输出失败就重复发起部署。

```bash
lyfk status
lyfk doctor
lyfk history
```

日常查询使用本实例登记的配置。实例尚未登记时拒绝查询。容器和网络的归属标签必须与登记的实例标识一致。命令名经过定制时，将示例中的 `lyfk` 换为本实例入口。
`lyraflockDeploymentPromotionReadiness/v3` 记录计划和候选摘要、候选验收、正式存储缺席证据及告警码。
首次启动后单独核验正式入口的 TLS、路由和身份验证边界。
状态中可查看 `deployment_kind`、`deployment_status`、`deployment_self_verified`、`installation_assets` 与
`operational_warning_codes`。人工 `status` 保留这些稳定码，同时按组件说明运行态检查，按
`OperationalWarningCode` 说明活动发布运维告警的事实来源、影响和安全处置；“证据无法取得”不会表述成
“已确认故障”。
机器文档不增加这些人工说明，也不包含凭据、完整权限列表或业务 readiness 推断。

`doctor` 的退出码固定为：0 正常、1 警告或已接受降级、2 不健康/合同失败、3 未归类内部错误。统一证据
文档的 `collection_status=partial` 返回 1，但仍输出可用来源；日志跟随被 Ctrl+C 中断返回 130；其他
稳定控制错误返回 2。

`status` 和 `doctor` 通过活动应用的备份绑定调用受管宿主 CLI，在登记的排他运维锁内核对目的中的密文及对应回执；
查询方不自行扫描目录。备份关闭时报告 `POSTGRES_BACKUP_DISABLED`。ACL 状态也不是由 systemd active 间接
推断；控制面使用活动 release 自身的边缘运行入口执行只读 `acl-check`，并把策略漂移作为独立检查报告。
`status.issues` 汇总已采集组件的漂移。完整检查按当前登记逐项核对安装材料、镜像和容器身份。
未登记、无法读取或实际身份不一致时，按诊断结果处理。非受管默认 builder
缓存无法查询和确认存在是两个独立告警，二者都不会触发清理。

安装资格由各阶段的实际检查决定。先核对同机保护清单、证书身份与密钥、数据库和宿主占用情况。
候选阶段验证镜像、构建器、Compose 和应用自检结果。启用备份时还需通过候选备份验证。
目标 Compose 须使用 `local` 日志驱动，backend 为 `100m/5/compress`，gateway 为 `20m/5/compress`。

## Profile 与首次部署

完整生产 env 只作为一次性导入输入。标准包首次安装可由
[`package prepare --env`](#1-人工部署)直接导入并冻结到选定布局，使用随包 Python，无需先准备全局工具。
首次安装可由完整环境声明生成 Profile。

```bash
read -r -p '完整生产 env 绝对路径：' COMPLETE_ENV_FILE
read -r -p '新 Profile 输出绝对路径：' PROFILE_OUTPUT
read -r -p '知识库安装记录绝对路径：' KNOWLEDGE_INSTALLATION
read -r -p '同机实例保护清单绝对路径：' PROTECTED_INSTANCES
"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" profile-import \
  --env "$COMPLETE_ENV_FILE" \
  --knowledge-installation "$KNOWLEDGE_INSTALLATION" \
  --protected-instances-file "$PROTECTED_INSTANCES" \
  --output "$PROFILE_OUTPUT"
```

导入时必须提供完整的 env 文件和所需参数。程序不会沿用已有 Profile 中的设置。`DEPLOYMENT_ROOT` 的默认值根据 `AI_INSTANCE_ROOT` 计算。

### 同机实例保护清单

Profile 的 `DEPLOY_PROTECTED_INSTANCES_FILE` 与知识安装输入的 `protected_instances_file`
指向操作者维护的同一保护清单。部署、知识安装与工作台安装统一通过可信 POSIX 文件边界读取：
文件须为 `root:root 0644` 的单链接普通文件，父链由 root 独占写入且不含链接。
格式由 `agent_contracts.deployment.protected_instances` 定义。
以下为格式示例，必须按实际保留实例逐项填写，不能从名字推测或漏掉已停止的实例：

```json
{
  "schema": "lyraflockProtectedInstances/v1",
  "instances": [
    {
      "instance_ref": "production",
      "roots": ["/data/lyraflock/deployments/production", "/data/lyraflock/instances/production", "/etc/lyraflock/instances/production", "/data/lyraflock/postgres/production"],
      "command_names": ["lyfk", "lyfk-production"],
      "ports": [19181, 25433],
      "networks": ["172.29.18.0/24", "172.30.1.0/24", "172.30.2.0/24", "172.30.3.0/24"]
    }
  ]
}
```

每条记录的五个字段均必填，资源数组可为空；没有保留实例时仍须明确填写 `instances: []`。
保护清单不包含待安装实例自身。目录包含关系双向检查，所有宿主端口按端口号保护；
网络必须为规范的私有 IPv4 `/24`。明确共享的只读离线资产与模型文件不登记为独占可写根，
共享模型服务继续遵守其原有容量与使用锁。

计划将清单原文摘要写入 `inputs.protected_instances_digest`，候选与首次启用持锁复核；
知识服务安装器在预检及写入实例数据或发布服务制品前复核，并把摘要写入安装记录。
现场端口可绑定、Docker 网络或宿主路由无冲突等检查继续执行，不能用空保护清单替代真实宿主预检。
保护清单变更后需重新核对现场并生成计划。不得复用已被其他实例占用的端口、服务或存储位置。

输入 env、输出 Profile、Secret/TLS 文件必须是不同普通文件。env 和 Profile 每行使用一个大写键赋值。
等号两侧的空白会被移除，需要保留的前后空格应写在成对引号内。起始引号未闭合时，导入会报告行号。
Profile 中的 `APP_PUBLIC_BINDINGS`
只供控制面发布宿主端口和安装 ACL，不注入 backend/gateway。外部调用 IPv4 集合由 TLS 根
中的 `server.identity.json` 独立登记，允许 NAT 场景下与宿主本地绑定不同；创建与证书签发流程见
[边缘安全运行手册](edge_security/README.md)。Profile 只保存操作者事实；commit、构建时间、镜像 tag、
Compose 项目、存储引用和网络均由 plan 派生。首次安装须显式指定 Profile。
控制面联合核对指针、存储、索引、unit、容器、项目、网络和正式端口。
若无法证明目标空闲，则停止安装。中断恢复只接纳同一未完成事务精确登记的对象。

### 工作台 HTTPS 地址与访问来源

一个实例使用一个浏览器站点。网关的宿主监听配置与允许访问的客户端地址分开登记。
以下仅为部署 Profile 的网络片段。请替换示例地址，证书须覆盖用户实际访问的主机名或 IP。

```dotenv
DEPLOYMENT_PROFILE_SCHEMA=lyraflockDeploymentProfile/v4
DEPLOY_PROTECTED_INSTANCES_FILE=/etc/lyraflock/protected-instances.json
PLUGIN_CONFIGURATION_HOST_FILE=/etc/lyraflock-ai-beta/plugins/plugins.json
APP_PUBLIC_BINDINGS='[{"bind_ipv4":"10.20.0.10","port":9443}]'
EDGE_ALLOWED_SOURCE_CIDRS='10.30.0.10/32 10.30.0.11/32'
```

控制面将已登记的监听映射到网关的内部 TLS 端口。宿主必须拥有绑定地址，端口必须可用。
`EDGE_ALLOWED_SOURCE_CIDRS` 中每项都是获准来源的单个 IPv4 地址，使用 `/32`，不能重复。按客户端经过网络转换后的实际来源登记。
宿主访问规则和网关共同限制入口。登录、来源校验和数据权限仍由工作台独立执行。改变监听或访问范围需要重新生成并核对计划。

Profile、公共身份和边缘策略须符合各自解析器声明的版本，字段见[配置参考](../docs/governance/configuration_reference.md)。
重启使用已冻结的材料，不改写历史配置。

同一首装 journal 的 owner intent 允许接续 `empty revision=0`、同身份的生产 `preparing`，或同身份、
`source=empty` 的 `prepared`、`publishing`、`active`。`preparing` 使用原 binding、插件输入及当前
revision 续作 `prepare-empty`；`prepared` 和 `publishing` 使用当前 revision 继续 `promote`。
`publishing` 由原数据库发布回执判定是否只需补齐宿主状态；`active` 只补齐绑定，不重新准备数据库。
候选放弃后留下的非零 EMPTY 必须保留原 plan/run 与存储，核清原事务后再处理，
不能以旧意图自动重新创建。配置迁移只生成新的 Profile 与计划，不改写历史冻结证据或扩大恢复授权。

应用 PostgreSQL 的正式、候选和工作台首装共用 v2 受管请求；角色闭集、受保护实例检查、私密目录与
完整字段示例见[应用 PostgreSQL 首装合同](APPLICATION_POSTGRES.md)。

### 模型参数与调用预算

使用三份实例声明的工作台在 `models.json` 编辑模型绑定，编译生成应用环境和物理槽位。端点或容量调整使用 `config publish`，追加模型使用 `config add-models`。两类发布的排空范围和验收命令见[实例配置手册](../docs/governance/instance-configuration.md)。

模型服务绑定通过 `LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_OPTIONS` 设置，格式为分号分隔的 `key=value`。
vLLM options 配置端点、模型标识、允许目标、上下文容量和传输限额；凭据使用独立受管文件。
服务绑定在首次安装时确定。追加模型见[实例配置](../docs/governance/instance-configuration.md)。Ollama 使用静态生成参数。

vLLM 的生成策略在本实例数据库中管理。管理员通过工作台“模型配置”或 `lyfk model` 读写模板支持的全部档位，
保存后新任务立即生效，无需重启；已受理任务、续执行、恢复和子任务使用原快照。
支持 medium 的模板初始默认使用 medium，单次调用预算 300 秒。其余模板默认使用 off，预算 180 秒。各档初值、更新格式和修订冲突处理见
[模型配置](../docs/governance/model_configuration.md)。vLLM 不接受温度和超时环境覆盖，生成参数由实例策略管理。

调用排队、分词、生成共用快照的单次预算，并受原任务剩余期限约束；未知派发不会自动重试。
模型客户端启动、关闭及迟到清理受独立生命周期上限约束，调整生成预算不会延长清理等待。
使用固定环境配置时，共享容量由 `LYRAFLOCK_AI_MODEL_GATEWAY_MAX_CONCURRENCY` 设置，应用、评测及容量清单必须一致；变更前排空调用，不在线重建共享锁文件。

空数据库初始化时为支持档位的模型写入首个策略修订。进程启动核验结构指纹，结构不匹配时拒绝运行；读取策略时若修订缺失，则返回不可用。上述路径均不自动迁移或补写。
评测受理时保存任务模型快照，安装期
`task-model-provider.json` 只包含部署绑定及应用环境。评测执行器从原输入制品读取快照，不访问最新策略数据库。

### 更换模型提供方与服务分卡

模型服务独立部署，应用以 `LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_REF` 与
`LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_OPTIONS` 选择已注册实现。vLLM 使用 `vllm_chat_http_v1` 和原生
`/v1/chat/completions`，Ollama 使用 `ollama_native_http_v2` 和原生 `/api/chat`。
两者的工具调用及结构化输出默认关闭。按实际验证结果逐项声明 `tools=true` 与 `structured_output=true`。首个聊天绑定可只提供文本。需要读取附件、强制检索或调用 MCP 时，再按实际服务能力启用工具调用。
实际版本、镜像摘要、权重 revision、模板摘要和 GPU UUID 属于部署配置与证据，
不写入业务代码或公共默认配置。生成、重排与嵌入各有独立服务、接口和显存预算；聊天 provider 不承担重排，
知识检索也不因安装了重排模型而自动增加处理阶段。

更换提供方协议时，核对所有活动调用方及其受管配置，排空受影响用途，再通过各自的安装或发布入口更新工作台、知识查询绑定与正式应用。
通过固定环境部署的工作台、正式容器和评测指向同一服务时必须使用同一 origin、同一共享容量目录与相同的
`LYRAFLOCK_AI_MODEL_GATEWAY_MAX_CONCURRENCY`。默认容量仍为 1；多并发由部署发布固定槽位，
不能通过重命名地址或在线重建锁文件扩大容量。服务内最大序列数与客户端共享派发容量分别核验。

应用对模型依赖的 readiness 只检查 TCP/TLS 可达性。外部模型服务须另行验收实际文本、工具续接、
流式终态与取消回收；vLLM 还需核对 `/health` 与 `/v1/models`。这些真实服务冒烟不由 candidate、
发布 readiness 或 self-check 执行；端口可达不代表模型功能验收通过。
恢复沿原安装与发布入口执行，保留业务库及新产生的数据。模型服务失败不能自动回落到另一模型或重发结果未知的请求。

### 为独立实例指定嵌入运行时

默认安装沿用发行候选的模型和推理服务。想复用现有 CPU 推理程序或更换向量模型时，先在**独立实例**核验程序、模型和分词器，再建立新索引。以下入口适用于独立管理的 TEI 兼容进程。整机安装器仍按默认 GPU 制品和设备预检，不会自动将 GPU 镜像替换为 CPU 程序。

在 Linux 发行目录使用与当前版本匹配的 Python 环境。准备四个规范化的绝对路径，避免符号链接。
`SETTINGS` 是选择文件，`ENGINE` 是已核验来源和摘要的可执行文件，`MODEL_ROOT` 仅含本次服务使用的模型文件。
`OUTPUT` 必须是模型目录外的新文件。先在私有目录构建，不直接写入运行中的实例。

```bash
python -B -m scripts.operations.embedding_instance \
  --settings "$SETTINGS" --executable "$ENGINE" \
  --model-root "$MODEL_ROOT" --output "$OUTPUT"
```

下面的选择文件沿用发行版模型和分词配置。将 `executable_sha256` 换成程序对应的 64 位小写十六进制摘要。数值类型、池化方法与批量上限须与模型及引擎一致。

```json
{
  "model": null,
  "runtime": {
    "component": "local-tei",
    "protocol": "tei_internal_http_v1",
    "executable_sha256": "<已核验的程序摘要>",
    "dtype": "float32",
    "pooling": "last-token",
    "max_batch_requests": 4
  }
}
```

- 使用发行版模型时，一并准备[候选清单](../docs/knowledge_base/contract/candidate-lock.json)指定的分词上限文件。程序会拒绝缺件、多余文件和内容不符的目录。请勿覆盖发布清单或共享模型目录。
- 更换模型时，将 `model` 换为含 `component`、`repository`、`revision`、`tokenizer_layout`、`files`、`dimension`、`distance`、`document_instruction`、`query_instruction`、`document_max_tokens`、`query_max_tokens` 的对象。`revision` 是 40 位小写提交号，`files` 按相对路径列出所有模型文件的 SHA-256。支持 BPE 与 WordPiece。使用单个 `model.safetensors`，维度和分词上限须与 `config.json`、`sentence_bert_config.json` 一致。文件范围见[实例校验器](../src/knowledge_base/adapters/embedding_instance.py)。
- 核对输出的 `profile`、`prose_capacity` 和 `startup_argv`，在隔离网络内用返回参数启动已校验程序，按 `--model-id` 指定的位置只读挂载模型。检查服务的 `/info`、截断策略和真实向量输出。生成选择文件不会启动进程、安装服务或分配设备。
- 停止相关实例写入。将同一个输出文件作为 root 所有、权限 `0444` 的普通文件提供给建库、查询和评测进程，进程内路径固定为 `/etc/lyraflock-kb/embedding-instance.json`。容器需另行配置只读挂载。未提供该文件的进程使用发行版默认配置。不要在进程运行期间替换文件。
- 各端重启后核对 `vector_profile_digest`。即使向量维度相同，摘要发生变化也必须独立建库、重新发布并复验检索。回退时一并恢复旧服务、实例文件、分词器、数据库、索引与内容副本。

### 知识库查询安装绑定

Profile 的 `DEPLOY_KNOWLEDGE_INSTALLATION` 必须显式绑定既有知识库安装记录。导入时登记路径，
计划阶段核验安装身份和读取能力。该键只供控制面采集，不进入应用环境。当前接入受管隔离安装的 `isolated_root/run_ref/source_commit` 记录，
不从任意生产目录推导安装身份。记录须为 root 所有、`0600` 的单链接普通文件；控制面从记录重开
批准根并核对安装源码、候选合同、查询材料与权威凭据，以及知识数据网和嵌入网。知识库安装器拥有
基础设施、网络和角色授权，应用发布器只拥有查询容器的附件与自身 release 材料。

查询模型投影按安装声明选择应用读取身份。容器实例没有原生操作者时使用固定应用 UID/GID，
工作台使用已核原生账号的主组。各实例使用各自的身份读取配置及私密文件。

运行策略 v9 的 Compose 文件顺序固定为基础文件、`deploy/compose.knowledge.json`、阶段覆盖文件。
后端以只读 bind 挂载查询配置、模型清单、探针、时区 wheel、tokenizer、记录和规范内容根。
应用账户和离线评测账户可遍历记录目录，读取探针及指定验证记录。规范内容根还允许 `kbctl` 账户遍历。
PostgreSQL 查询与 Qdrant 只读凭据单独挂载。副本归应用 UID/GID 所有且为 `0400`，父目录由 root 独占。
网关只连接应用网络。候选后端使用知识数据网与嵌入网的 `.21`，正式后端使用 `.20`；两个网络均为
外部资源，清理不删除知识库网络或其他实例。

计划冻结静态文件摘要、目录位置与权限、网络 ID 和阶段地址，不递归冻结业务目录。环境、绑定、
系统会先保存 Compose 片段和凭据副本，再登记部署计划。中断后继续执行时，原计划只使用本次发布时保存的文件，并重新检查
实际文件和网络是否与记录一致。系统不会根据当前安装记录重新生成这些文件，也不会用轮换后的凭据覆盖原副本。
如果无法确认容器是否已启动，只有原容器的文件链、项目、服务、镜像及三个网络的连接都与计划一致时，才能继续使用它。停止并清理后，
要确认本计划中的容器已断开网络。下次启动前，需重新检查是否有可用槽位。恢复时使用按当前规范保存的原始文件链。

## 发布流程

### 1. 人工部署

使用源码首次安装时显式指定 Profile：

```bash
read -r -p '首次安装 Profile 绝对路径：' PROFILE_PATH
SOURCE_ROOT="$(pwd -P)"
./lyfk deploy --profile "$PROFILE_PATH" --source-root "$SOURCE_ROOT"
```

已核验的标准容器包使用自己的入口与预制镜像；`PACKAGE_ROOT` 是解包目录的绝对路径：

```bash
read -r -p '标准包解包目录绝对路径：' PACKAGE_ROOT
read -r -p '部署 Profile 绝对路径：' PROFILE_PATH
"$PACKAGE_ROOT/lyfk" deploy --package --profile "$PROFILE_PATH" --source-root "$PACKAGE_ROOT"
```

新安装需要自定义上层根，或需要先保存材料、补充离线资源时，直接使用同一包入口导入完整 env 并准备稳定目录。
`AI_INSTANCE_ROOT` 留空或省略时，从所选安装根派生为 `instances/<目录名>/runtime`；显式填写时须与该
位置一致。已明确的外部 Secret、TLS 和插件配置路径保持原值，冲突配置会停止准备。

```bash
read -r -p '安装根绝对路径：' INSTALL_ROOT
read -r -p '实例稳定目录名：' DIRECTORY_NAME
read -r -p '完整生产 env 绝对路径：' COMPLETE_ENV_FILE
read -r -p '知识库安装记录绝对路径：' KNOWLEDGE_INSTALLATION
read -r -p '同机实例保护清单绝对路径：' PROTECTED_INSTANCES
"$PACKAGE_ROOT/lyfk" package prepare --package-root "$PACKAGE_ROOT" \
  --root "$INSTALL_ROOT" --directory-name "$DIRECTORY_NAME" --env "$COMPLETE_ENV_FILE" \
  --knowledge-installation "$KNOWLEDGE_INSTALLATION" --protected-instances-file "$PROTECTED_INSTANCES"
```

配置导入与准备共用同一次解析的安装布局。可用 `--command-name` 和 `--network-cidr` 选择命令名与子网。
已经持有匹配目标的稀疏配置时，可用 `--profile` 代替 `--env`
及其导入参数；准备不会静默改写该 Profile 的实例根。

准备动作核验包及配置，将程序和管理运行时保存到本实例受控的稳定包目录，记录冻结输入和资源状态；
后续部署计划另行确定发布目录。准备不启动服务、不创建生产成功记录，也不把缺件当作部署失败。
回执给出准备 ID、稳定包目录、解释器、冻结 Profile 及实际可执行的下一步命令。容器包在原介质移走后，使用回执中的稳定入口与
`deploy --preparation <准备 ID>` 继续；续作明确选择同一 `--deployment-root`，不能混入另一份 Profile、
源码根或 `--package`。管理包只准备管理能力，回执提供同一准备记录的清单导出命令；业务部署需要另行
准备含完整镜像的容器包，补充资源不会把管理包转换为容器包。
已有实例可从未绑定的包入口执行 `package prepare --package-root <目标包> --deployment-root <部署根>` 沿用活动 Profile，
或显式提供新 Profile；有效历史路径原位使用，不自动搬迁。

长期部署根、运行数据、配置和共享资源应按职责选取稳定位置；日期或版本目录用于发布制品、备份和审计归档，
不要将解包、下载或试验目录作为长期维护入口。准备会在写入记录前拒绝 Profile 中指向原包目录的宿主依赖，
包括经符号链接指回包目录的路径；诊断给出需修正的字段。外部 Secret、TLS、知识库安装记录和资源须先在
各自受管的稳定位置就绪，再使用这些路径准备，不能只复制程序后删除原介质中的配置。

用回执中的稳定入口执行 `deployment-export --deployment-root <部署根> --preparation <准备 ID>`，
核对输出文件 `configuration.path_dependencies` 的声明层和冻结层：每项列出配置字段、宿主路径及用途。
它只投影现有 Profile，不读取凭据正文或递归扫描磁盘，也不证明路径存在、资源可用或目录可删除。
安装记录内部路径、解释器链接、容器挂载和其他保留发布的引用仍需专项核验。已部署实例同样可从自己的
`deployment-export` 检查冻结路径；历史引用不能通过改写冻结材料直接消除。

路径从 `InstallationLayout` 一次派生，稳定目录名与机器实例 ID 分离：

| 相对安装根的路径                                 | 用途与保留规则                                           |
|--------------------------------------------------|----------------------------------------------------------|
| `instances/<目录名>/deployment/`                 | 计划、运行记录、索引、活动指针和实例锁                   |
| `…/deployment/releases/<release_id>/`            | 本次准备或安装的程序、管理运行时和冻结材料               |
| `…/deployment/control/deployments/preparations/` | 准备意图、冻结 Profile 和包描述                          |
| `instances/<目录名>/runtime/`                    | 实例数据、缓存和日志                                     |
| `instances/<目录名>/config/`                     | 实例配置及按权限隔离的 Secret 和 TLS 文件                |
| `resources/`                                     | 按原锁内容身份共享的离线原件；补件不改变产品版本和包描述 |

现场导出沿用 `deployment/evidence/exports`，没有第二个默认导出目录。包准备的临时目录与稳定包目录位于
同一文件系统，验证后原子发布；资产补件继续使用资产所有者的暂存规则。完整路径预算包含包内成员、
最终目录、暂存目录和真实原子文件名，按 Linux 文件系统字节限制检查，中文与空格路径使用同一流程。
目录信任、链接、权限和多实例保护仍由原入口校验。

资源缺失时，回执和 `deployment-export --preparation <准备 ID>` 保留用途、固定身份及实际路径。
补齐同身份资源后续作会重新核验新候选需要的原件；已有正式事务优先按原 journal 恢复，不用新的
资源准备覆盖原恢复意图。准备记录中的 `prepared` 仅说明管理材料已准备，`resources_ready` 说明资源
观察结果，二者都不代表服务就绪或生产验收通过。

补充资源时，`RELEASE_ROOT`、`DEPLOY_PYTHON` 使用准备回执的 `locations.package_root`、
`locations.python`，`ASSET_ROOT` 使用该准备记录冻结的 `OFFLINE_ASSET_ROOT`，位于程序包目录外；不得改指原交付介质。
`PRODUCT_INDEX` 为同一产品发行的受信索引，`SOURCE_ASSET_ROOT` 为资源介质目录：

```bash
"$DEPLOY_PYTHON" -IBS "$RELEASE_ROOT/scripts/assets/__main__.py" prepare \
  --package-root "$RELEASE_ROOT" --asset-root "$ASSET_ROOT" --index "$PRODUCT_INDEX" \
  --source-asset-root "$SOURCE_ASSET_ROOT"
"$DEPLOY_PYTHON" -IBS "$RELEASE_ROOT/scripts/assets/__main__.py" status \
  --package-root "$RELEASE_ROOT" --asset-root "$ASSET_ROOT"
```

准备保存已绑定索引的原字节；介质移除后，后续查询与补件可以省略 `--index`。包模式沿用冻结的平台和
模块，不重新选择当前源码依赖；本地导入不查询 Git、凭据或网络。需要从同一产品发行补件时显式加
`--online`，仅缺件路径才准备原锁 ORAS。资源位置、只读查询和联网条件见
[标准包资源消费](../scripts/README.md#标准包的资源查询与补充)。完成后使用原准备回执的续作命令。

`--package` 也适用于 `release plan` 和机器 `candidate`。包输入核验固定描述、全部成员、Linux/amd64
容器能力及管理格式，不要求 Git 检出。原件复制到本实例 release 后，候选与恢复消费该固定快照；
长期入口使用同一 release 的管理解释器，不依赖原交付介质。查询失败不能当作镜像 tag 不存在，已有异内容
tag 会阻止载入；预制镜像仍经过原运行模块、自检和首次启用流程。该路径不创建、查询或清理 Buildx 构建器，
`status` 和 `doctor` 将构建器检查明确报告为不适用。

源码计划使用 `lyraflockDeploymentPlan/v6`，预制包使用 `lyraflockDeploymentPlan/v7`，两者均为 `deployment_kind=install`。
计划冻结同机保护清单、TLS 公共身份、镜像来源与身份、候选备份规则、登记摘要和 15 分钟观察要求。
恢复时复核本计划以外的登记记录及原始输入，防止在占用状态变化后继续写入。
候选、正式安装和中断恢复只执行[事务合同](control_plane/contracts.py)规定的当前计划与运行记录。
浏览器会话和身份凭据不写入发布计划、版本快照或部署回执。

### 2. candidate、自检与一次确认

上一节的单次 `lyfk deploy` 调用内部先完成完整基线分类、Profile/Schema、公共身份和证书结构、宿主
容量及所选输入检查，再在隔离项目中构建或载入候选镜像。随后按固定顺序验证空应用 PG 数据库、
已启用的备份制品、实际 backend、临时 TLS 边界和无凭据 401，并运行镜像内 `lyraflockDeploymentSelfCheck/v2`：

候选先复制并登记不可变发布快照，再从最终 release 验证包内管理解释器及宿主能力；宿主预检失败时保留
快照和 journal 供核验续跑，尚不创建候选服务。宿主文件预检只核操作者提供的上游 Secret 与 TLS 文件。
候选 PostgreSQL 使用独立、与计划实例和代次一致的
安装请求，由 `storage_prepared` 创建并登记角色及连接文件；配置预检随后核验全部文件的属主、权限和
完整父链。不得为通过宿主预检复制生产数据库凭据到候选，也不得让运行应用创建或修复部署凭据。
生产 PG 运行角色在中央 Secret 绑定中声明角色键，安装器直接使用该绑定的文件名、属主和权限；运行
目录须独立、初始为空且由 root 私有控制，文件持久化后才发布规定的目录遍历权限。维护、迁移与只读
角色继续使用 root 私密目录，不复制第二套运行凭据，也没有安装后的手工 `chmod` 步骤。
PG 资源登记只验证角色文件的私密性与数据库身份，允许所有者只读或读写；正式挂载前仍严格按中央
Secret 合同核验运行文件及父目录，不能把“私密文件可读”当成“发布材料已经合格”。
角色凭据与存储治理密钥均属于实例，不能从共享 Secret 根继承。安装器保留 root 治理密钥供初始化、
维护和备份使用，并按中央绑定将同一密钥材料发布到实例运行 Secret；后端只读取该只读副本。
候选与正式实例各自使用独立的密钥和治理账本。

候选清理把独立 PostgreSQL 项目纳入同一事务。删除候选根前，先将完整容器与网络身份、容量采样
单位文件、PGDATA 的 device/inode 及外部登记文件摘要冻结到 run journal。应用容器退出后停止采样，
删除精确 PG 容器和独占默认网络，再清除登记文件与 PGDATA，最后删除候选 tombstone。恢复只接受
原清单的剩余子集；新增容器、外部挂载、网络成员、单位覆盖或文件替换均阻断清理。缺席证明同时
覆盖这些资源，不能仅凭候选目录消失判定完成。未登记的父目录和备份仓库不递归清除；部分安装
若尚未形成完整独立登记，保留现场供对账，不通过重新发现对象扩大原清理范围。

1. 容器使用冻结 backend image ID、登记的候选网络、非 root、只读根文件系统和临时 tmpfs，
   只挂载该候选实例的会话运行角色 Secret。实例、数据库和存储代次与冻结计划逐项核对；
   容量门禁使用该实例真实数据库大小和受限宿主采样。
2. 自检使用测试账号、固定模型替身和候选 PostgreSQL。验证未登录访问被拒绝，检查写请求保护、工作台启动信息与会话的创建、读取、列举和删除。
   普通消息先返回受理回执，再订阅本轮事件并核对最终任务结果。
3. 合成插件通过真实插件管理器和任务派发产生七条完整记录，预览只展示五条；通过
   `task.prepare_answer` 声明依据并完成回答。公开任务详情、步骤及结果卡片核对实际调用，
   再通过所属对话的结果读取接口分页取得第六、七条，证明完整存储没有被预览截断。
4. 回执的 Catalog identity 与 supported 摘要来自应用授权目录，active 摘要对应本次成功执行的隔离
   自检工具；控制面将回执与 backend image、冻结配置绑定。30 秒超时、中断或失败都通过 cidfile
   复核并精确清理一次性容器。失败标明合成检查项；清理成功保留原始失败摘要，
   清理失败则保留清理错误供恢复使用。

隔离自检不访问真实模型。静态校验覆盖实例身份、访问来源、网关证书和 Profile 格式。
模型可用性与用户权限需要在对应的工作台和模型服务上另行验证。

全部必需检查通过后，交互终端显示摘要并要求一次精确确认 `PROMOTE_<plan-id>`。
控制面取得部署排他锁，持久绑定确认与计划摘要，复核正式环境、公共身份、候选验收和登记记录。
发现漂移时停止执行。

run 进入 `promoting`，或首装提交点后进入 `committed_needs_attention` 时，同一 `lyfk deploy` 沿原
journal 恢复。
恢复沿用原确认，`promotion_attempt` 与 `candidate_validation_attempt` 必须保留原身份并与归档序号闭合；
缺失、为空或错序时分别返回 `PROMOTION_JOURNAL_DRIFT` 或 `CANDIDATE_VALIDATION_ATTEMPT_DRIFT`，
保持服务状态并核对原始 journal。首装在提交点前进入
`rollback_failed_after_failed_promote` 或 `rollback_failed_after_interrupted_promote` 时，原 `deploy`/`promote`
入口先接续原 inverse，复核边缘已停并保留正式存储；完成后返回诊断，下一次再沿原 plan 继续发布。
恢复不重复 candidate 或创建新计划；继续发布前仍须核验发布资格回执。`promoted` 幂等返回当前摘要。


组合发布命令 `lyfk deploy` 要求 stdin 与 stderr 同时连接交互终端；无交互自动化应显式调用低层
`candidate` 和 `promote` 机器命令，不得向组合入口注入第二套隐式确认。

单独执行机器候选流程时，将本次候选的 `plan_id` 写入通用动作确认变量。首次请求先用相同 Profile 和
安装输入执行只读 `plan`；恢复已有候选时使用原 journal 中的计划身份。`candidate` 优先匹配并复核已登记候选的
冻结输入与生产基线，没有匹配项才计算新计划；不接受 `--plan` 覆盖。后续 promotion readiness 仍完整执行
生产资格检查：

已安装环境的 `lyfk status` 直接展示活动 `plan_id` 和计划文件路径，`lyfk history` 展示每条登记
记录的 `plan_id` 和计划文件路径；`status` 同时展示本次查询实际解析的冻结 Profile 路径。需要取消
candidate，或执行 promote 时，从这两个只读入口复制真实值，不按目录形态或 release 名猜测。刚由
下述只读 `plan` 生成、尚未成为活动发布的计划，则直接使用该次输出的 `plan_id`。以下示例使用源码输入。

```bash
lyfk status
read -r -p '复制上方冻结 Profile 路径：' PROFILE_PATH
SOURCE_ROOT="$(pwd -P)"
"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" plan --profile "$PROFILE_PATH" --source-root "$SOURCE_ROOT" --mode candidate
read -r -p '复制上方输出的 plan_id：' PLAN_ID

DEPLOY_CONFIRMATION="APPLY_CANDIDATE_${PLAN_ID}" \
"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" candidate \
  --profile "$PROFILE_PATH" \
  --source-root "$SOURCE_ROOT"
```

同一安装的所有操作均使用已登记快照、解释器和运行策略。计划身份、拓扑、中央绑定和实际资源须一致。
生产入口由本次安装的受信解释器和冻结模板生成。缺少记录、路径或身份不匹配时，禁止覆盖现有文件。
详见[当前输入与登记历史](GOVERNANCE.md#当前输入与登记历史)。

### 3. candidate 行为

源码 candidate 在项目专用 `docker-container` Buildx builder 中以 `--load` 构建三类受控镜像；builder 无公开
端口。backend/operations 位于同一 Dockerfile 和 BuildKit DAG，但从只含正式 distribution 与公共用户的
`runtime-base` 分别形成 sibling target；operations 绑定已验证 backend image ID，却不继承 backend 的
脚本、启动器或运行清单文件层，也不回读 Engine 本地 tag。Dockerfile 使用锁定 BuildKit 自带的 frontend，
不在构建开始前下载浮动 `# syntax` 镜像。Engine mirror 只通过 `0600` 临时配置交给 Buildx，登记完成后
立即删除。嵌套配置或入口文件的 context COPY 使用 symbolic mode，避免把叶文件的八进制 mode 误投影给
缺失父目录；运行验收同时要求派生应用目录属于角色用户且精确为 `0755`。既有专用 builder 配置
漂移时保留缓存状态并按同名登记重建。candidate 准备阶段启动独立网络和空应用 PG 数据库上的 backend；它不创建
正式 gateway、不安装 systemd，也不发布公共端口。准备验收会临时启动候选 gateway，并只将其 TLS 监听
发布到宿主 loopback 的 Docker 动态端口；边界探针完成后立即按完整容器身份删除 gateway 并证明端口无
登记占用。self-check 另以只连接候选网络的一次性容器访问该候选 PG，回执写入后 candidate backend、
网络和空库存储按
精确身份清理；只有清理完成且核验通过才进入 `candidate_passed`。

候选子网由 v5 拓扑显式分配 Docker bridge 网关 `.1`、backend `.2` 与 gateway `.3`；控制面从同一
已选子网把 bridge 网关派生为候选探针的唯一允许来源 `/32`。服务地址不得占用 bridge 网关，宿主回环地址也不
作为容器实际来源写入候选 ACL。

每个镜像构建使用 `--progress=plain`、3600 秒硬上限和 600 秒无输出上限；任一输出流产生新字节都会
刷新活动时间。交互入口每 60 秒只在 stderr 输出角色、已耗时和空闲时长，JSON stdout 与非 TTY 输出
不含心跳。空应用 PG 数据库激活后，若备份已启用，受管宿主入口创建全 cluster 加密备份并核验 GCM、
`pg_verifybackup`、文件闭集、清单与数据库谱系；关闭时记录 `disabled` 和绑定摘要。
制品校验不启动恢复数据库，实际恢复由独立的 `restore-rehearsal` 入口验证。
candidate evidence 只记录镜像、配置、Catalog、supported/active 摘要与固定
检查结果，不保存测试会话信息、消息正文或外部调用证据。

```bash
lyfk history
read -r -p '复制上方待取消计划的文件路径：' PLAN_PATH
lyfk candidate-abort --plan "$PLAN_PATH"
```

入口从登记计划生成并显示精确的 `ABORT_CANDIDATE_<plan-id>` 确认词；核对目标后输入该确认词。
取消在锁内复核 plan/run、基线及 Compose project、容器、镜像、label、network 和候选存储归属，不要求
backend 仍健康，也不触碰 install 确认后初始化的正式存储。清理完成且证明无候选 runtime 后，run 进入
清理终态；无法证明清理时保持 `candidate_cleanup_failed`，不得把残留对象记为已删除。
仅完成或失败于正式 readiness、尚无确认和正式存储或阶段变更的有效尝试，仍可取消候选；尝试身份保留在 journal。
readiness 留下正式环境投影时，取消过程从冻结计划重建候选投影，核对两侧摘要后才恢复；任何漂移均拒绝清理。
首装候选进入 `cancelled_candidate_cleaned` 后，可使用新的源码或配置重新首装。原 plan/run 和索引保留，
仍参与历史审计与计划身份计算；新首装继续核验正式存储、unit、入口、端口及实例容器和网络均不存在。
`failed_candidate_cleaned` 仍允许原事务续跑；要更换输入，先对该 plan 完成 `candidate-abort`。
失败回退仅在独占数据库资源全部清理完成后解除旧清理清单；续跑首装按新建资源重新冻结身份。
中断或清理失败仍保留原清单，禁止重新发现对象扩大删除范围。
若受管 abort intent 已经落盘，同一 `candidate-abort` 只复核和清理原 plan 冻结范围内的剩余对象，
不扩大目标。

### 4. promote 固定阶段

| 阶段                          | 核验与操作                                     | 阶段上限 |
|-------------------------------|------------------------------------------------|---------:|
| `production_preflight_passed` | 持久化安装意图，初始化并复核正式空库与存储绑定 |   300 秒 |
| `shared_network_ready`        | 核对资源占用，准备本实例的网络                 |    30 秒 |
| `new_backend_started`         | 核对网络边界和 ACL，启动后端                   |    90 秒 |
| `new_gateway_created`         | 创建网关并登记容器身份                         |    20 秒 |
| `new_edge_installed`          | 安装并校验实例入口和宿主单元                   |    60 秒 |
| `new_edge_started`            | 先记录提交点，再启动边缘服务                   |    20 秒 |
| `new_release_accepted`        | 验证入口 TLS、路由、身份验证和运行绑定         |    45 秒 |
| `new_release_observed`        | 在第 5、15 分钟分别复核服务状态                |   930 秒 |

提交点之前失败时，控制面按逆序清理本计划已登记的临时运行对象，保留正式存储。
每条清理命令最多 180 秒，所属阶段时限更短时按较短时限执行。
清理中断后只能继续原事务。提交点之后可能已有新写入，不再自动清理运行对象。
修复故障后以原参数继续部署，核对 `lyfk status`、`lyfk doctor` 和原计划的观察记录。

### 5. 安装后检查

核对实际运行的镜像、主机服务、实例身份和日志。已启用备份的实例按[备份范围](#备份范围)建立首份数据副本，
按[恢复检查](#恢复检查)在同一版本的独立空目标验证恢复。候选验收使用的合成数据不能替代正式备份。
默认 builder 的缓存归属不明确，诊断只报告风险，不自动删除。镜像源配置的诊断只展示数量与合规结论。

## 日志、诊断与支持包

### 保留与采集

由控制面创建的 backend/gateway 使用 Docker `local` 驱动和 `max-file=5`、`compress=true`；backend
的 `max-size=100m`，单容器轮转上界约 500 MiB，gateway 的 `max-size=20m`，单容器上界约 100 MiB。
保留两个完整版本时，四个保留容器的日志合计上界约 1.2 GiB。Caddy 向 stdout 输出经过字段删除和
路由分类、等待控制面归一化的结构化 access log；该边缘事件不包含完整请求对象、响应头、用户标识、
原始路径、查询参数、请求头或客户端地址。Uvicorn 原始 access log 处于关闭状态，避免重复记录。

控制面按活动 release 冻结的 Compose 项目名与服务名查询容器自身的精确标签登记，不重放 Compose；
随后只向唯一完整容器 ID 调用 `docker logs --timestamps`，不读取 Docker 内部日志文件。目标容器使用
`none` 驱动时返回 `LOGGING_UNAVAILABLE_DRIVER_NONE`，该容器没有可读取的历史日志。日志进程与身份
查询使用同一个策略控制环境，不会因调用终端残留的 Docker endpoint 或代理变量而读取另一运行环境。

工作台后端的服务名由发布源码 `pyproject.toml` 中的 `tool.lyraflock.operator.workbench-log-unit` 指定。
`logs workbench` 从 systemd 读取该服务的 `LogNamespace` 和规范 `Id`，以后者匹配 `_SYSTEMD_UNIT`。
运行账号须有权读取该 journal。部署容器可用 `--profile` 或 `--deployment-root` 选择实例，
`logs all` 汇总所选实例的 backend 和 gateway。

### 安全与完整性边界

用 Gateway access event 定位边缘安全问题。此类事件的内容与完整性均不足以重放请求或提供强一致审计。需要合规留存的认证和业务事实分别由对应的 PostgreSQL 审计记录。

正常观测时，工作台入站与上游 HTTP 调用各尝试记录一次开始、一次终态。会话、前端、模型和上游 HTTP 各自记录 Trace 所需的引用、阶段、数量和有界异常，请求响应正文与完整业务 DTO 禁止写入诊断事件。校验、格式化、stdout、容器或磁盘故障可能造成事件缺失，原调用仍按自身结果返回。

### 查询与人工显示

按请求定位时使用响应的 `X-Trace-Id` 或日志中的“链路=”值。查询前端诊断交付时使用响应体中的 `data.log_ref`。

```bash
lyfk logs workbench --tail 100 --follow
lyfk logs backend --tail 500 --since 30m
read -r -p '输入 X-Trace-Id 或日志“链路=”值：' TRACE_ID
lyfk logs backend --trace-id "$TRACE_ID"
read -r -p '输入前端诊断响应的 data.log_ref：' LOG_REF
lyfk logs all --log-ref "$LOG_REF"
lyfk logs all --follow
lyfk logs all --follow --color always
lyfk logs backend --color never > backend.log
```

`--tail` 范围 1–5000；`--since` 接受非零、单位严格按 `h`/`m`/`s` 降序的正整数 Go duration 子集
（如 `30m`、`1h30m15s`），或携带 `Z`/数值偏移且日历有效的 RFC3339 时刻。`d`/`w`、单位倒序、
低位分量溢出和超过 Go `time.Duration` 上限的值会在查询前报错。
`--trace-id` 匹配事件的顶层 Trace，`--log-ref` 匹配前端诊断及其网关回执。两者同时指定时取交集。
按号查询默认扫描最近 24 小时，显式 `--tail` 先对每个来源取尾，再筛选。可用带时区的 `--until` 固定终点。普通查看与跟随默认取最近 200 条。
人工有限查询按来源和阶段汇总已读取明细中的成功核权。使用 `--expand-success` 展开。按 Trace 或反馈号查询、实时跟随及机器输出均逐条返回。工作台运行概况可展开成功核权，按任务、操作或 Trace 定位时会直接展示明细。来源读取中断时仍显示已读取的明细与汇总，并报告覆盖缺口。

人工 `lyfk` 将每个事件压成一行，顺序为时间、严重性、服务、上下文和消息。人读时间固定按
`Asia/Shanghai` 显示；消息与上下文字段中的控制字符会显式转义。

- 严重性标签为 `【调试】`、`【信息】`、`【警告】`、`【错误】`、`【严重】` 或 `【未分级】`；服务标签为
  `服务=后端（backend）`、`服务=网关（gateway）` 或 `服务=工作台（workbench）`。
- 核心字段使用 `事件=`、`链路=`、`操作=` 和 `结果=`；非负整数耗时另列 `耗时=`，100–599 的整数
  HTTP 状态另列 `http_status=`，202 同时显示 `http_disposition=accepted`。事件中的上下文与异常分别以
  `context=` 和 `exception=` 显示紧凑 JSON，保留其他上下文字段的原名和值。
  工作台上传阶段等只有结构化字段的记录直接显示脱敏后的紧凑 JSON。
- 缺少合法 `level` 与 `event_name` 的行属于原始输出。包含 `Traceback`、`unhandled error`、
  `unhandled exception` 或 `fatal error` 时标为 `【严重】【原始输出】`，其余标为
  `【未分级】【原始输出】`。这些标签仅用于人工显示。

`--color auto|always|never` 的默认值为 `auto`：`auto` 仅在 human 输出写入 TTY 时为固定严重性标签加色，
`always` 在人工管道中也加色，`never` 始终输出无 ANSI 文本。ANSI 只包裹警告、错误和严重标签，并立即复位；
消息与字段值不含控制码。JSON 输出无论 `--color` 取值为何始终无 ANSI，适用于脚本、支持包和其他机器消费者。

工作台按 Trace 或反馈号查询达到读取预算时，诊断中的 `--after-cursor` 可追加到原命令。续查沿用原终点，从上一条已扫描记录之后继续。同一微秒内的事件以 journal 位置区分。原位置已轮转时，CLI 报告覆盖缺口。Docker 日志没有稳定行游标，达到预算时按 `--since`、`--until` 拆分时间窗。

### 统一证据查询

正式网关自答的 403、404 使用网关生成的 `X-Trace-Id`，可在网关日志按同一值查到状态和耗时。
代理请求使用后端确认的响应 Trace。工作台浏览器的反馈号由工作台生成。历史网关记录缺号时可按时间和 `route_class` 定位。
证据查询按登记的生效时间选取日志段，核对容器与镜像。`visibility.release_segments` 记录窗口、可见首末记录和读取状态。
部署索引缺失、日志轮转或查询预算不足时会留下缺口。按 Trace 返回的事件包含来源发布号。

`evidence query` 按 Trace 汇集 HTTP、任务生命周期、认证和业务审计、前端及模型诊断。
以下示例先查询默认窗口，再将窗口设为两小时、明细上限设为 800 条。

```bash
read -r -p '输入业务响应 X-Trace-Id 或日志“链路=”值：' TRACE_ID
lyfk evidence query --trace-id "$TRACE_ID"
lyfk evidence query --trace-id "$TRACE_ID" --since 2h --limit 800
lyfk evidence summary

read -r -p '实例部署根绝对路径：' DEPLOYMENT_ROOT
"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" evidence-query --deployment-root "$DEPLOYMENT_ROOT" --trace-id "$TRACE_ID"
"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" evidence-summary --deployment-root "$DEPLOYMENT_ROOT"
```

#### OpenTelemetry 导出

`lyfk evidence query --trace-id <Trace> --since 15m --otlp` 在标准输出生成独立的 `lyraflockEvidenceOtlp/v1` 文档，包含采集号、明细完整性和每个来源的窗口覆盖。默认查询使用 `lyraflockEvidenceQuery/v7`。显式选择导出后，`.otlp.logs` 与 `.otlp.traces` 分别是可直接提交给 OTLP/HTTP 接收端的请求体。保留原查询退出码与来源覆盖；缺失时长或开始记录的事件仍作为日志交付。以下命令使用已保存的查询结果和部署方配置的本地接收端。

```sh
jq -c '.otlp.logs' evidence.json | curl --fail-with-body -H 'Content-Type: application/json' --data-binary @- http://127.0.0.1:4318/v1/logs
jq -c '.otlp.traces' evidence.json | curl --fail-with-body -H 'Content-Type: application/json' --data-binary @- http://127.0.0.1:4318/v1/traces
```

导出收窄到登记字段，`lyraflock.trace_ref` 保存本地反馈号。采集及传输在业务进程之外执行。协议依据 [W3C Trace Context](https://www.w3.org/TR/trace-context/) 和 [OTLP](https://opentelemetry.io/docs/specs/otlp/)。

#### 指标与值班查询

`evidence summary` 的机器结果按服务给出 `aggregates["stdout.<服务>"].metrics`。每个系列的
`observations` 是该窗口实际看到的对应事件数，`outcomes` 区分成功、拒绝、失败、降级、取消、断连与未知。
只计终态，服务端和网关分别计量。一次请求可在两层各有一个终态。耗时来自产生端单调时钟，单位毫秒；
`duration_buckets` 是互斥分桶，右端点包含在桶内，最后一桶无上限。各桶之和为 `duration_count`。
同一服务的 `metrics.by_release` 按来源发布号拆开系列。发布身份缺失的事件仅计入服务合计。未记录时长的事件仍进入结果分母。产线轮转、扫描预算、来源状态及可见时段随同一份结果返回。

| 读数                                                                                                    | 来源及分母                                                                                                        |
|---------------------------------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------|
| `http.server`、`http.edge`                                                                              | 后端请求终态、网关响应各自的总数。文件下载按操作登记的状态码、媒体类型和必需响应头判定成功。业务拒绝与 5xx 分列。 |
| `model.task_queue_wait`、`model.admission_wait`、`model.provider_execution`                             | 各次模型调用实际报告的阶段。重试若发起新的调用，按新的一次计入。                                                  |
| `worker.execution_tool`、`worker.execution_sources`、`worker.execution_identity`、`worker.read_sources` | 工具执行或核权阶段的实际完成次数与耗时。对应的 `worker.retry.<阶段>` 只计已有恢复尝试的阶段样本，各阶段分别计量。 |
| `model.provider`、`upstream.http`                                                                       | 各自在本层报告的调用结果与耗时。                                                                                  |
| `stream.first_content`、`stream.first_publish`、`stream.summary`、`stream.transport_summary`            | 模型尝试、答案发布与传输分别计量。首段正文取有实际时间的尝试。                                                    |
| `conversation_postgres.current_task_queue`                                                              | 查询事务观察当时处于 queued / running 的任务数，历史时间窗也返回当前快照。                                        |
| `sources`、`visibility`、就绪检查 `observability`                                                       | 采集源状态、保留边界及最近 60 秒进程输出健康。来源不可读与无观测流量分别记录。                                    |

以下示例对机器入口 `evidence-summary --since 5m` 的 JSON 执行。建议初值使用五分钟内至少 20 个网关终态；
连续两个窗口满足条件时通知，连续两个有流量的正常窗口恢复。分母不足时静默并显示低流量。
部署方可按流量和响应目标调整阈值。

```sh
jq '.aggregates["stdout.gateway"].metrics | (.duration_upper_bounds_ms // [] | index(2000)) as $cut |
    .series["http.edge"] | select(.observations >= 20) |
    {error_rate: ((.outcomes.failed // 0) / .observations),
     over_2s_ratio: (if $cut != null and .duration_count >= 20
                     then ((.duration_buckets[($cut + 1):] | add) / .duration_count) else null end)} |
    select(.error_rate >= 0.05 or (.over_2s_ratio != null and .over_2s_ratio >= 0.05))' summary.json
jq '.aggregates.conversation_postgres.current_task_queue | select(.queued >= 20)' summary.json
jq '.sources | to_entries[] | select(.value.status == "unavailable" or .value.code == "STDOUT_RELEASE_COVERAGE_GAP") |
    {source: .key, reason: .value.code}' summary.json
```

积压按相同持续窗口观察，降到 10 以下两个窗口后恢复。来源告警连续两次查询不可读时触发，可读时恢复；
已停用或未部署的组件按部署配置静默。追查时固定同一 `--since`、`--until`，在工作台过滤错误，
或从业务回执取得反馈号，用 `lyfk evidence query --trace-id <Trace>` 查看对应请求和上游终态。

机器输出与支持包中的查询和汇总文档分别使用 `lyraflockEvidenceQuery/v7`、`lyraflockEvidenceSummary/v7`。
`release.storage.schemas` 保留各登记域的版本、DDL 指纹与目录摘要，表示持久状态中的登记事实；现场目录仍需独立核验。
文档不包含顶层 `model_gateway` 汇总；外部脚本按 `schema` 分派，字段缺失不表示模型调用为零。
支持包按自身 `schema` 解释，摘要投影仅接受当前查询合同。模型排障使用下述诊断事件；
`aggregates` 中的事件计数不能直接替代模型调用次数、成功率或耗时统计。

按 Trace 查询使用响应或日志中的安全引用。stdout 对整个窗口计数，只将命中该 Trace 的记录作为脱敏明细返回。明细按时间归并，
默认保留最近 500 条，允许设置为 1–1000 条。完整事件数组另有 28 MiB 上限。任一上限裁掉较早记录时，
查询报告 `partial/EVIDENCE_RESULT_TRUNCATED`，每条保留的事件保持完整。`evidence summary` 直接返回同一窗口的来源状态、完整性和聚合。
两者的 `--since` 默认 `24h`，可使用正整数 `d/h/m/s` 相对窗口或带时区 RFC3339 起点；`--until`
省略时取当前 UTC，显式终点不得晚于当前 UTC，任一窗口最长 7 天。查询、Docker、PostgreSQL 和
结果文档共享同一微秒精度边界。所有来源共享 5 秒采集期限；Docker 进程收尾只使用剩余预算，不为
wait/terminate/kill 分别重开超时。PostgreSQL 启动、Schema 校验和查询共用 2 秒采集预算，并受采集剩余时间
限制。无论查询成功或失败，CLI 都会等待连接池关闭，因此进程的总耗时可能超过 5 秒的采集预算。

stdout 按发布窗口读取登记的 backend 和 gateway 容器；当前发布缺少原容器身份或原容器在返回首条记录前读取失败时，
收集器尝试活动绑定，保留原段缺口，读取的记录计入同一预算。PostgreSQL 使用活动 storage generation 绑定的 `identity_reader`、`core_reader` 只读身份。前端和模型诊断属于 backend stdout 来源。collector 只读取
一次活动 release 的 resolved env，并据此证明两个审计域各自的精确保留期；不得用 Settings 默认值
代替活动运行事实。每个来源独立报告 `complete|partial|unavailable|disabled|not_applicable`、稳定原因码、
扫描/命中数量与截断状态。来源失败、轮转可见性不完整、全局超时或最终事件截断都只把总
`collection_status` 降为 `partial`，已验证的其他来源仍交付。`emission_guarantee=best_effort` 表示 stdout
事件可能因 fail-open 写入、容器轮转或查询窗口而缺失；不得把 started 没有 completed 直接解释成业务
仍在执行，也不得把 `partial` 结果宣称为完整审计。

宿主启动控制面时不加载 PostgreSQL 驱动。实际读取数据库证据才加载该依赖；驱动缺失时对应来源返回
`POSTGRES_DRIVER_UNAVAILABLE`，整份查询保持 `partial`，不影响状态、发布及已验证的其他证据来源。

PostgreSQL 审计精确按活动秒级保留值计算覆盖起点；查询窗口早于任一来源可承诺范围时，该来源即使零命中也
返回 `partial`、`truncated=true` 和对应 `*_RETENTION_GAP`。stdout 在收集时校验 v3 外层合同、
顶层 Trace、时间和尺寸，并替换事件中的凭据；只有匹配 trace 的完整事件进入有界明细。
非法容器行按原始输出规则有界投影，
链接、身份漂移或尺寸越界仍使对应来源不可用或查询失败。PostgreSQL 只读事务在同一一致快照中
按 UTC 整数微秒字段与保留期索引过滤、排序和聚合；来源 `scanned` 表示索引候选行数。
认证、业务写入器、迁移校验、清理任务和 Settings 共同保证精确 604800 秒保留窗口；
活动值或持久行不符合合同时来源为 `unavailable`，不能按默认保留期推算。
审计投影不会返回主体、token、授权空间或业务对象绑定；stdout trace 明细
保留对应诊断上下文。事件的 `http_status` 为 202 时，
证据增加 `http_disposition=accepted`，表示请求已受理或仍在处理。异步工作是否完成以其终态记录为准。
模型资源准入等待和提供方端口执行耗时记录在 `model.gateway.phase`；提供方请求与终态分别记录为
`model.provider.request`、`model.provider.response`。这些事件随 trace 明细交付，并按事件名计入
stdout 窗口聚合；事件数量表示已采集记录数。

正文 SSE 的连接状态、耗时和观察字节来自 HTTP 生命周期诊断；这些值不证明客户端已收到完整事件。
续读位置以客户端最后解析完成的 `event_id` 为准，服务端用任务库中的单调序号核验。诊断日志不记录逐帧正文或游标。

### 机器事件协议

backend 和 Caddy stdout JSON 都是控制面未信任的内部候选，不声明对外机器 Schema。机器入口完成
凭据替换和尺寸投影后使用 `lyraflockDeploymentLogEvent/v3`，固定包含 `schema`、`release_id`、`service`、
规范为九位小数 UTC 的 `docker_timestamp`、凭据脱敏后的完整 `event` 和 `truncated`；单条原始或
结构化事件最多 4 MiB。backend 的 `event` 字段保留 `event_name`、`trace_id`、`operation_id`、`status`
以及上游受控事件中完整的嵌套 `context` 和 `exception`。运维投影保留收到的排障事实并执行凭据转换，
不会恢复产生端已排除的业务正文，也不把日志脱敏当作任意内容留存许可。
gateway access JSON 被规范为 `http.edge.request.completed` 后进入同一 v3 外层文档；普通或畸形 Caddy
输出只保留有界凭据脱敏消息。统一 evidence 的 trace 查询保留完整匹配事件，summary 只投影来源状态、
完整性和计数。stdout 仍因无法证明 Docker 轮转前不存在记录而报告 `partial`、
`STDOUT_RETENTION_GAP_UNKNOWN`。支持包的 `registered_metadata/v1` 投影保存匹配记录的时间、
受控结果、耗时、调用引用和安全异常位置。未登记的 stdout 事件归为 `unregistered`，摘要按该类别计数。
发布失败资料导出阶段、时间与退出码，原始输出留在受限现场。

工作台事件使用 `lyraflockWorkbenchJournalEvent/v1`。`journal_timestamp` 取自 journal 的 UTC 接收时间，
`service` 为 `workbench`，`event` 和 `truncated` 沿用应用日志的脱敏与尺寸规则。

### 顺序与资源上限

容器的有限历史读取使用 `docker logs --timestamps`，在 OS 进程边界把 Docker stdout/stderr 合并到单一
二进制管道；每行验证 RFC3339Nano 前缀并规范化为 `docker_timestamp`，移除消息中的 Docker 前缀后，
按同一 Docker Engine 提供的 UTC 时间全局归并，同一纳秒按登记服务顺序稳定消歧，但不把时间顺序解释
为跨进程因果关系。缺失或非法时间戳会失败关闭。有限 `all` 按登记服务逐步启动日志来源，取得当前来源
的首个事件或确认其结束后，再启动下一来源；归并器为每路保留一个前瞻事件。整个查询共享 60 秒期限，
全部服务共同受 512 MiB 原始扫描预算，并分别受 4 MiB 原始单行和 `--tail` 行数上限约束；
`--follow` 不设总时长或累计总量上限，但保持 64 KiB 分块、4 MiB 单行、有界队列与 4 MiB 单事件，
并按多个登记容器日志进程进入共享有界队列的到达顺序即时交付。跟随退出时，本次日志进程和读取线程
共用一次 5 秒清理期限；无法完成回收时报告 `DOCKER_LOGS_CLEANUP_FAILED`。超过原始边界返回
`DOCKER_LOG_RAW_LIMIT_EXCEEDED`；单行超限需要修复产生日志的服务，而非重启跟随命令。

### 部署清单

`lyfk deployment-export` 采集当前实例的部署资料，默认保存到实例部署根下的 `evidence/exports`。
清单使用 `lyraflockDeploymentExport/v1`，分别列出声明配置、冻结配置、源码与产品身份、资源绑定和采集缺口；
每份读取材料保留来源路径与采集时间。它只读取有界登记文件，不遍历源码、模型或业务数据，也不启动
应用、连接数据库或读取凭据文件。全次文件读取共用 64 MiB 预算，缓存命中不重复计入；额度不足时保留
已取得事实，并报告 `partial/EXPORT_COLLECTION_LIMIT`。静态采集可在纯标准库 Python 中完成，不依赖
活动 Profile。

镜像身份只取自 run 已登记的内容 ID，未登记角色单独列出，不用包声明或配置回填。候选尚未通过时的
合法子集标为未齐备；候选通过及正式安装状态缺少角色则标为登记异常，两者均保留已知身份并返回 `partial`。

```bash
lyfk deployment-export
lyfk deployment-export --observe
lyfk deployment-export --stdout
```

安装入口从冻结绑定确认所属实例与命令名；局部 Profile 或派生策略、拓扑材料缺损列入采集缺口。
源码入口须通过 `--deployment-root` 或包含绝对部署根的 `--profile` 明确选择目标。
`--output` 可选择受控目录中的新绝对文件路径，与 `--stdout` 互斥。
默认输出目录按需创建，文件以 `0600` 原子写入且不覆盖已有文件；失败不会改写到当前目录或标准输出。
普通人工输出显示文件位置与采集完整性，显式 `--stdout` 在人工和机器入口都输出完整 JSON。

配置披露由该 release 随附的字段合同决定：凭据值和不透明结构不输出，凭据文件只保留路径引用，
未知字段仅计数。字段合同不匹配、材料缺失或损坏会形成明确的 `partial` 缺口；无法确认实例归属时停止。
`--observe` 追加一次服务和 systemd 快速观察，复用五秒协作预算。服务不健康与观察未完成分别表达；
精确标签查询成功但容器不存在时记录 `present=false`、`running=false`，不作为采集缺口；查询失败或身份歧义仍为部分采集。
采集期间检测到登记材料变化或消失时，保留已取得的静态材料及来源，撤销运行观察并报告一致性缺口。

尚无活动版本且只有一个规范准备记录时，导出自动选中该记录；多个记录须用 `--preparation <准备 ID>`
明确选择，不按时间猜测。准备态只读取冻结描述、Profile 和必要的小型资源元数据，不遍历或哈希镜像、
模型原件，也不启动管理运行时探针。外部资源元数据不可得时保留已确认的产品和配置事实，并单独列出
资源缺口；历史资源观察不等于当前齐备。未知准备格式标记 `unsupported`，损坏材料标记 `invalid`。

保存回执使用 `lyraflockDeploymentExportReceipt/v1`，包含实际路径、大小、摘要和同次采集完整性。
完整采集退出码为 `0`，部分采集为 `1`；文件保存成功不表示部署健康。现场清单用于实例交接与核对，
产品发行的验证摘要由构建流程独立生成。

### 支持包

`lyraflockSupportBundle/v3` 包含 manifest、status、doctor、最近 20 条历史、存储结构和凭据轮换状态、诊断失败摘要和
`evidence/summary.json`；提供 `--trace-id` 时再增加同一窗口的 `evidence/trace.json`。它复用统一
collector，不重复打包每服务原始日志，也不包含 env、Secret、原始 inspect、完整 journal 或配置文件。
诊断失败摘要覆盖这些历史记录的当前尝试与已归档发布尝试，按失败时刻保留最新 20 条并限制总字节数。
任一独立区段不可用或证据不是 complete 时，manifest 与命令回执都明确标记
`collection_status=partial`，同时保留其他成功区段；发射保证固定为 `best_effort`。

支持包证据窗口默认 24 小时、最长 7 天；详细 trace 成员复用统一默认 500 条及 28 MiB 事件明细预算。
加入来源状态等元数据后的完整 trace 成员仍固定最多 28 MiB；若完整成员超过预算，按时间保留能够完整装入的最新事件并将证据完整性标记为
`partial/EVIDENCE_RESULT_TRUNCATED`，不会截断单条事件或把仍可用的整份 Trace 替换为不可用占位。
完整压缩包最多 32 MiB。输出父目录必须预先存在，其完整目录链须由 root 独占且不可通过
链接替换；控制面不代建父目录，也不覆盖同名文件。输出文件以独占创建方式写入并固定为 `0600`。
人工命令的成功回执会显示控制面实际解析并创建的绝对路径，交接时应复制该路径，不要根据当前目录猜测输出文件位置。

先准备支持包输出目录，再从下面两种创建方式中选择一种：

```bash
install -d -o root -g root -m 0700 /root/lyraflock-support
```

仅需汇总证据时：

```bash
LYRAFLOCK_SUPPORT_BUNDLE="/root/lyraflock-support/lyraflock-support-$(date -u +%Y%m%dT%H%M%SZ).tar.gz"
lyfk support-bundle --output "$LYRAFLOCK_SUPPORT_BUNDLE"
```

需要携带详细 Trace 证据时，`TRACE_ID` 取自业务响应 `X-Trace-Id` 或日志“链路=”字段：

```bash
read -r -p '输入业务响应 X-Trace-Id 或日志“链路=”值：' TRACE_ID
LYRAFLOCK_SUPPORT_BUNDLE="/root/lyraflock-support/lyraflock-support-trace-$(date -u +%Y%m%dT%H%M%SZ).tar.gz"
lyfk support-bundle --output "$LYRAFLOCK_SUPPORT_BUNDLE" --trace-id "$TRACE_ID"
```

### 证书与边缘诊断

证书状态检查从活动 release 读取 backend 入口合同，以该 release 已登记 backend 容器的精确镜像执行内置探针，
并只读挂载叶证书和私钥。容器的精确项目/服务标签和镜像内容身份用于定位执行镜像，检查不依赖
plan/run 中的 operations 镜像登记。一次性容器显式使用 Python 入口和 root 身份，在无网络、只读根、
去除全部能力后仅恢复 `DAC_READ_SEARCH` 读取 root-only 私钥。正式 TLS 边缘验收直接运行 target
operations 中的当前探针，不覆盖应用代码、env、配置或凭据；两类检查都不改变活动容器，也不是运行时
热更新入口。

<a id="备份-catalog"></a>

## 备份目录与登记信息

最小单机部署可将安装输入 `backup` 及应用、资源登记中的 `backup_binding` 明确设为 `null`。
这时，候选记录会保留 `disabled` 状态和应用绑定摘要。
在这种配置下，无需挂载其他主机的存储，也不会执行备份或恢复演练。数据库容量检查和日常维护仍会照常运行。
如果手动执行备份命令，将收到 `POSTGRES_BACKUP_DISABLED`。启用备份后，系统才会执行下列完整检查。

请以 Linux root 身份运行备份命令。程序会从唯一的 `application-postgres.json` 中读取已登记的 `backup_binding`，
并使用受管主机上的 Python 和指定的模块命令。备份配置明确了来源实例、专用复制角色、受管代码根目录、所有写入方、工作卷及异机备份位置。
入口核对资源登记中的配置摘要，缺失异机目的登记时拒绝执行。创建流程在冻结窗口内完成全 cluster
`pg_basebackup`、`pg_verifybackup`、文件清单绑定和 AES-256-GCM 密文落盘；释放冻结窗口后独立回读，
验证成功才登记制品回执并更新 `latest`。备份 Secret、明文和原始业务数据不会进入回执。

```bash
lyfk backup list
read -r -p '复制上方待验证的备份集引用：' BACKUP_SET_REF
lyfk backup verify --backup-set-ref "$BACKUP_SET_REF"
lyfk backup prune
```

`POSTGRES_BACKUP_OPERATION_BUSY` 表示同实例的备份维护锁已被占用；`POSTGRES_BACKUP_CATALOG_CONFLICT`
表示目录已改变，需重新预览。命令未成功返回时，先核对目录与原操作结果；失败回执损坏或截断时显示
`BACKUP_CATALOG_OPERATION_FAILED`，不展示原始子进程输出。

prune 固定保留最新十组：先生成目录预览和 SHA-256 digest，要求 `PRUNE_BACKUPS_<digest>`，
再在同一锁内核对目录并真实验证最新保留制品，仅删除精确匹配的旧密文。未知残片、链接、摘要漂移或
验证失败均在删除前阻断。创建全量备份需要独立的受管维护窗口。

`verify` 验证密文认证、清单、来源谱系及 PostgreSQL 备份文件与 WAL 完整性，不启动数据库。
独立的 `restore-rehearsal` 恢复演练启动候选，核对数据库和代次谱系、Schema/catalog，并重放最新外部删除与撤权账本；
候选未完成治理重放及独立 ready 回读前不开放，不能覆盖活动实例或回退到旧账本。
完整格式、约 64 GiB 的单制品认证上限与定时入口见 [PostgreSQL 备份与恢复](../scripts/postgres_backup/README.md)。

## 生产验收与交付记录

从独立客户端验证正式站点。核对源码或包摘要、冻结计划、运行记录、实际容器、服务和证书。
确认 `promoted` 后读取完整 `status` 和 `doctor`，逐项说明未采集项和告警。
对确实启用的能力执行真实业务验收，保留必要的请求追踪号、结果摘要和权限拒绝记录。

### 工作台验收

从获准客户端访问证书覆盖的站点。核对首页登录、同源接口、角色菜单和深链刷新。退出登录后重用旧会话应被拒绝。
用有权访问的两位用户建立分属不同组织的任务，检查跨账号读取、文件下载、旧引用和重放均受当前权限约束。
切换智能体后保留会话，分别验证并行任务、追问、选择性重试和服务重启。对比任务回执与派发次数，确认外部副作用未被重放。

按部署声明验证知识检索、原文、OCR、图片理解、报告和授权工具。使用受控 MCP 服务核对工具发现、分页、试调限制、调用次数和撤权。
模型暂时不可用时，登录和权限管理应可继续使用，受影响的任务要说明原因。记录真实请求结果和服务端审计摘要。

交付报告只保留提交、计划与运行引用、观察结果、备份安全引用、诊断和业务验收结论。
不记录生产配置、地址或凭据。源码身份、验证范围及离线传输流程见
[精确源码与离线 bundle 交付](../docs/governance/source_bundle_delivery.md)。

## 全新安装与同版本恢复

首次安装请使用[实例初始化](workbench_host/README.md#安装与日常使用)，为新实例单独准备目录、运行环境、数据库、知识存储、账号和密钥。
预发布版只接受全新初始化。首次正式发布的版本将成为后续版本升级的起点。

应用库和知识库分别使用专用的 PostgreSQL 18 数据库。应用库首装前不应有用户模式、旧的默认授权或已有业务结构。
知识库允许初始化服务建立的角色、模式和权限基线。安装时在事务锁内核对，已安装的知识库只能核对当前完整目录。
两个库都要求保留空的 `public` 模式。预置的排序规则、词典等对象也会阻止安装。
大对象、逻辑复制发布、本库订阅、事件触发器、外部数据包装器和默认 `plpgsql` 以外的扩展同样会被拒绝。
若检查失败，保留原库及其备份，另行准备干净的数据库。数据库名称不同也要检查创建时继承的模板内容。

### 备份范围

[全量备份与隔离恢复](../scripts/postgres_backup/README.md)负责应用数据库、登记的附件目录和治理账本。
账号、组织、会话、任务、智能体及 OCR 原件与识别结果均在应用数据库内。备份密钥由管理者独立保管。
知识服务使用独立的数据库、向量集合、原文与规范内容文件。单独的应用数据库备份不包含这些内容。
保存实际运行版本、配置和模型绑定的校验值，密钥保存在单独的受控位置。

1. 禁止新写入，排空任务和导入作业，停止写入服务。记录数据库身份、存储代次、删除与撤权进度、活动知识版本及向量配置摘要。
2. 在同一停写窗口保存知识服务数据库、向量存储和内容根的一致副本。使用数据库或存储引擎提供的备份接口，或在服务正常停机后封存冷副本。逐个核对文件清单和摘要。
3. 通过受管备份入口生成应用备份并验证。备份引用、校验值和对应的知识副本清单成对保管。保留最新的独立治理账本。不得使用归档中的旧权限覆盖后续撤权或删除事实。

### 恢复检查

1. 仅在使用同一发行版本的隔离空目标恢复。核对绑定、工具版本、恢复预算、备份完整性和目标目录，禁止覆盖运行中的实例。
2. 按[恢复演练](../scripts/postgres_backup/README.md#隔离恢复与演练)校验应用数据、恢复附件并核对最新清理记录。知识副本按相同的数据库、索引、模型与内容身份恢复到独立服务，重新核实授权与删除进度。
3. 从隔离工作台登录，对照账号、组织、智能体、会话、任务及文件摘要。用有权和无权账号分别验证附件、知识问答、引用原页、分享撤销和已删除资料。未能证明备份成套、权限一致或内容完整时保持隔离。不要让演练环境接收正式流量。

## Schema 与凭据维护边界

首次安装直接创建当前版本所需的数据库结构。恢复只接受同版备份。
治理重放前核对各域版本、DDL 指纹、实际目录和持久格式，回执绑定来源与目标实例。
发现未知来源、结构或文件不一致时停止恢复，不修改版本标记。

控制面提供证书状态与凭据文件元数据审计；生产材料按职责独立轮换和演练。叶证书、根 CA、
备份密钥、模型提供方凭据和 MCP 认证材料的管理见
[凭据轮换手册](../docs/governance/credential_rotation.md)。

### 数据库基线与数据保全

恢复前记录版本、配置摘要、数据库与存储身份。保存相互对应的应用备份、知识副本、最新治理账本和校验清单。
按[隔离恢复入口](../scripts/postgres_backup/README.md#隔离恢复与演练)执行验证。
候选须使用独立空目标，禁止覆盖原实例。恢复和演练均不能重放结果未知或已产生外部副作用的任务。
校验完成后核对恢复回执、权限、附件和删除记录，保留原始数据和备份。

## OCR 独立推理服务

工作台批量 OCR 使用当前实例的独立批次和历史存储。会话附件复用实例已启用的单图适配器。专用引擎运行在独立模型环境，
视觉适配器可以复用支持所需输入和输出格式的模型服务。共用同一物理服务时须配置一致的资源身份、容量目录和并发额度。
会话的隔离解析进程使用项目锁定的 Pillow 为大图生成识别副本。Torch 和 Transformers 由独立模型环境管理。
插件、图片任务与历史保留边界见 [OCR 专项说明](../docs/plugins/ocr/README.md)。

若选择 Unlimited-OCR-2 专用引擎，部署记录须固定模型与远程代码提交、权重摘要、基础镜像完整摘要、覆盖包锁定文件、
服务源码摘要及全部参数。模型目录先按固定提交准备并核验，运行时使用 `local_files_only=True`，不能挂载
浮动 `main` 或在启动时更新包。既有专用环境记录以受信 GPU 镜像为基础，隔离 venv 沿用该镜像的
Torch 2.13.0+cu129、torchvision 0.28.0+cu129、Pillow 13.0.0，覆盖包为 Transformers 4.52.1、
tokenizers 0.21.4、huggingface-hub 0.36.0、addict 2.4.0、easydict 1.13。这些版本与对应的镜像摘要、
包文件摘要及安装回执共同界定该记录的环境；目标实例的验证结果以其实际部署和评测记录为准。
模型环境独立锁定，不修改项目锁文件或其他服务环境。

服务源码清单覆盖整个 `deploy/ocr` 包及包入口；其中 `unlimited_decode.py` 只适配已固定的
Unlimited-OCR-2 原生解码实现。工作进程在就绪前装配同一模型代码包内的固定评分函数，拒绝不符的
模型类或评分合同；每张图片只建立和释放本图缓存。改变模型或远程代码修订时，须重新核对块路由语义并用固定样本验证，
不能只替换权重后沿用旧性能证据。缓存限于单图调用，不需要跨请求缓存目录或额外启动预热任务。

在专用环境中，从冻结服务源码的根目录启动：

```bash
"$OCR_PYTHON" -B -m deploy.ocr.server \
  --configuration "$OCR_ROOT/runtime.json" \
  --model-directory "$OCR_ROOT/model" \
  --token-file "$OCR_ROOT/service-token" \
  --host 127.0.0.1 --port "$OCR_PORT"
```

`OCR_PYTHON` 指向独立环境的解释器，`OCR_ROOT` 指向实例私有目录；端口先查重。`runtime.json` 包含
`model_revision`（40 位提交）、`runtime_revision`（基础镜像、覆盖包和服务源码清单的 SHA-256）、
`preprocessing_revision="unlimited-single-image-rgb-exif-v1"`、`max_pixels=20000000`、
`memory_fraction=0.5`。`parameters_json` 是键排序、无多余空白的 JSON 字符串，示例值为
`{"max_crops":16,"max_new_tokens":16384,"max_page_tokens":0}`。模型服务参数与插件中的 `identity` 必须逐项一致。

容器部署只读挂载上述源码、模型、专用环境与 Secret，禁止挂载账号库、历史库或宿主根目录。宿主只绑定
loopback 端口，通过现有受控通道访问；容器内服务可以监听 `0.0.0.0`，不能将宿主映射改成公网监听。
执行前按 GPU UUID、空闲显存和已有负载选择设备，不按序号写死、不调整其他服务配额。记录内存和 CPU
限额；Triton 编译目录使用服务自有可执行临时目录，所有 Hugging Face、CUDA 和编译缓存均定向到该目录。
停止时只停止部署记录中的精确进程或容器 ID，确认工作进程退出及 GPU 资源释放；保留已保存资料。

部署声明使用 `plugin_id=ocr`、`implementation_ref=ocr.image-http.v2`。`models` 中每项声明适配器、
模型及预处理身份、端点和地址准入范围；`credential_refs` 只登记受信 Secret 引用，不写 token 明文。
可选模型、默认模型、模式和参数保存在实例配置中，由工作台或共用配置服务的 CLI 管理。
`plugins validate` 核验部署声明，`plugins refresh ocr` 排空并重建资源；保存策略与资源实际生效分别报告。

专用服务提供鉴权的 `POST /v1/info` 和 `POST /v1/recognize`，后者接收 `application/octet-stream`
图片及有界推理参数。启动先加载模型，每次识别核对固定身份，由工作台管理重试。
工作台批量识别以 `X-Trace-Id` 发送尝试编号，专用服务在已认证请求的 `stage=loaded`（按需加载）和
`stage=finished` 记录同一编号及耗时。客户端断连的结束码为 `ocr_client_disconnected`。
视觉对话服务须启用图像输入，按[识别能力](../docs/plugins/ocr/README.md)声明文字、表格、问答和结构化输出。
OCR 与聊天指向同一物理服务时，部署声明中的 `resource_identity`
须一致，各进程使用同一容量目录及额度；不同物理服务分别声明身份和容量。视觉 OCR 使用独立请求与预算，
不经过聊天任务或会话历史。

固定评测从仓库根使用与当前源码一致的已准备项目环境，经受控端点访问独立模型服务；清单与结果保存在仓外：

```bash
uv run --offline --no-sync python -B -m scripts.ocr_evaluation run --manifest "$OCR_EVALUATION/manifest.json" \
  --output "$OCR_EVALUATION/results" --endpoint "$OCR_ENDPOINT" \
  --allowed-host "$OCR_ALLOWED_HOST" --allowed-cidr "$OCR_ALLOWED_CIDR" \
  --token-file "$OCR_ROOT/service-token"
uv run --offline --no-sync python -B -m scripts.ocr_evaluation score --manifest "$OCR_EVALUATION/manifest.json" \
  --results "$OCR_EVALUATION/results" --output "$OCR_EVALUATION/report.json"
```

清单在推理前冻结图片摘要、来源、页码/裁剪、分辨率、标注及模型身份。推理逐图串行，不覆盖已有结果
目录；计分核对原清单、样本标识、推理身份及状态与结果文档的一致性，缺失回执计为失败。
显存采样、冷启动和释放证据由该实例外部采集，不把 GPU 评测加入普通单测或 CI。
完整报告与复核材料留在仓外，评测范围和计数口径见专项说明。

## Break-glass

仅在控制器无法运行时执行以下现场保全步骤。

- 保存 plan/run/candidate evidence 和当前 Docker/systemd 状态，但不把原始 inspect 放进支持包。
- 只操作 journal 中登记的精确对象；不使用通配符、前缀、目录扫描或全局 prune。
- 对正在运行的服务只做只读取证，不替换程序，不改变存储绑定。
- 提交点之前的未完成清理由原控制器按原记录接续。提交点后保留全部运行对象和写入数据。
- 不手工编辑 resolved env、release 指针、拓扑、runtime policy 或 systemd unit 来绕过控制器。
- 控制器恢复后从同一 plan/run 续作，不创建第二份人工状态记录。
