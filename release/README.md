<a id="当前发布身份"></a>

# 当前发布版本与构建信息

应用、模块和工具链的版本分别登记在 [current.json](current.json) 中。工作台的接口定义根据实际运行的路由生成，接口路径中的版本号单独维护。

- **查看版本**　先了解[身份字段](#身份字段)的含义，再查看[哪些文件由这些信息生成](#派生结果)，以及[如何检查它们是否一致](#验证入口)。
- **区分交付内容**　完整源码使用[项目首页](../README.md)。Python 包用 [PACKAGE.md](../PACKAGE.md) 作为独立元数据说明。标准包只收录显式登记的手册和资源，运行入口见[部署指南](../deploy/README.md)。
- **确认功能是否可用**　即使版本号相同，源码提交和配置也可能不同。请以目标实例的部署记录和验收结果为准。预发布版不能作为升级的起始版本。

## 源码与单机交付

**制作源码 ZIP**　在已准备开发依赖、能导入当前 `src/` 的干净 Git 检出中，从仓库根运行 `python -B -m scripts.release.source_archive --output ../source.zip`。把示例输出换成仓库外尚不存在的文件。归档保留提交中普通文件的内容和可执行位，附加 `release/source-manifest.json`。保存命令输出的归档 SHA-256。

**验证收到的 ZIP**　先与可信来源核对归档 SHA-256，再解压到新的空目录。使用[当前工具链](current.json)指定的 Python，在解压根目录打开新终端。把导入路径指向这份源码的 `src/`，避免误用本机已安装的版本。

```sh
PYTHONPATH="$PWD/src" python -B -m scripts.common.source_archive
```

在 PowerShell 中，先执行 `$env:PYTHONPATH = (Resolve-Path ./src).Path`，再运行 `python -B -m scripts.common.source_archive`。核对 `sourceCommit` 与可信提交一致、`sourceDirty` 为 `false`。`sourceStatus` 是包内清单的摘要，和归档本身的摘要分开核对。验证结束后关闭该终端。

Linux amd64 原生单机包使用[工作台制包步骤](../docs/development/workbench_package.md)。选择 `--runtime-mode workbench` 和同一提交的前端制品，不传 `--module` 或 `--images`。独立描述为 `lyraflockWorkbenchPackage/v1`，解压后按[原生单机指南](../deploy/quickstart.md)操作。下节的 Compose 镜像和安装附件由独立的容器发行工作流生成。

## 工作台单机容器发行

[单机容器手册](../deploy/standalone/README.md)介绍安装和维护。[工作台发行工作流](../.github/workflows/release-workbench.yml)只接受手动触发。默认只构建候选，公开上传限定在公开主仓库 `Xinbo-Liu/LyraFlock` 的受保护产品标签。原有私有仓库和 `-assets` 包保留原权限，受管运维镜像、私有工具输入和运行凭据没有公开上传入口。

<a id="download-workbench"></a>

### 下载和核验已发布的版本

**在线一键安装**　在主仓库的 [GitHub Releases](https://github.com/Xinbo-Liu/LyraFlock/releases) 选择提供 `install.sh` 的稳定发行，按[安装条件](../deploy/standalone/README.md#在线一键安装)准备主机，在空目录复制执行该版本说明中的一行 Bash 命令。命令完整下载入口并先核对说明中固定的 SHA-256，下载或核对失败时不执行。初始信任来自你确认的发行页和命令。若无法信任该页面，请独立确认受保护标签和源码后使用下方手动步骤。

发行版 `install.sh` 内含固定的仓库、标签和提交，无须追加参数。入口使用 GitHub CLI 验证 `SHA256SUMS` 的来源证明，限定仓库、签名工作流、标签、提交和托管运行器。通过后按该清单核对入口自身和四个安装附件。全程使用指定标签的下载地址，公开下载无需登录仓库。

**手动验签**　在独立空目录中用 Bash、curl、GitHub CLI（gh 2.102.0 或更新稳定版）、awk 和 sha256sum 下载并核验文件。输入从主仓库受保护标签确认的完整提交。首次验签需联网获取信任根。也可先在另一台验证机完成这些步骤，再将两个校验文件和四个安装附件原样转交给 Linux amd64 安装机。

```bash
(
  set -e
  repo=Xinbo-Liu/LyraFlock
  read -rp '产品标签（含 v） ' tag
  read -rp '对应的完整提交 ' commit
  [[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(b[1-9][0-9]*)?$ && "$commit" =~ ^[a-f0-9]{40}$ ]]
  url="https://github.com/$repo/releases/download/$tag"
  curl -q --proto '=https' --fail-early -fsSLO "$url/{SHA256SUMS,SHA256SUMS.jsonl}"
  GH_HOST=github.com gh attestation verify SHA256SUMS --bundle SHA256SUMS.jsonl --repo "$repo" \
    --signer-workflow "$repo/.github/workflows/release-workbench.yml" \
    --source-digest "$commit" --source-ref "refs/tags/$tag" --deny-self-hosted-runners
  for name in compose.yaml release-manifest.json maintain.sh workbench-guide.md; do
    curl -q --proto '=https' -fsSLO "$url/$name"
    awk -v name="$name" '$2 == name' SHA256SUMS | sha256sum --strict -c -
  done
)
```

确认来源验证成功，并看到四项文件的校验均通过。上述命令已逐项核验安装所需文件。只有下载了源码归档、许可及 SBOM 等全部附件时，才运行[全量校验](#验收和公开)。首次安装请阅读同版的 `workbench-guide.md`，在安装目录执行 `docker compose run --rm setup && docker compose up -d --wait`。

已有实例仅支持同版、同一 Docker 引擎内的停机迁移。迁移需要保留原容器和停机后未改变的原卷组。原卷丢失或发生后续写入时，备份无法用于灾难恢复或历史回滚。

### 第一次发布前

1. 将工作流合入默认分支，按[应用版本](current.json)确定产品标签，例如 `1.0.0` 对应 `v1.0.0`。在 GitHub 禁止更新和删除该标签。为 `workbench-packages` 和 `workbench-release` 两个环境分别配置必需审核人，仅允许目标产品标签部署。单维护者仓库由所有者分别核对并批准上传和公开，需允许发起者审批，不能将其计为独立复核。团队可改用独立审核人并禁止自批。核对 Actions 有权写入两个专用 GHCR 包、创建来源证明和发布正式附件。
2. 使用[供应链锁](supply-chain.lock.json)中的 Python、uv、PostgreSQL、Buildx、BuildKit 和 Actions。前端由资产入口准备同一提交的 npm 离线缓存。若 Alpine 原站轮换了已锁定的 musl-utils 包，工作流按相同仓库路径依次尝试华为和阿里镜像，只有大小和 SHA-256 均与锁一致的文件才进入资产准备。
3. 按[第三方声明](../THIRD_PARTY_NOTICES.md)检查实际交付的脚本、前端、原生二进制和系统库。随包的项目源码归档只包含当前项目提交。需提供额外许可或对应源码材料时，先在该提交中备齐并核对，再允许分发。查看 Trivy 的漏洞报告，按本页的适用性规则记录结论，未完成复核时不批准上传。

### 构建和上传

使用已认证的 GitHub CLI。推送到 `main` 不会触发发行。在打标签前，可用 `gh workflow run release-workbench.yml -R Xinbo-Liu/LyraFlock --ref main -f publish=false` 检查候选构建。候选通过后，核对主分支提交并为该提交创建受保护的产品标签。演练产生的附件不能替代发布任务的输入。

以下正式发行命令要求干净检出和**已经存在**的产品标签。先确认标签指向要发布的完整提交。

```bash
repo=Xinbo-Liu/LyraFlock
tag=v$(jq -r .release_version release/current.json)
commit=$(git rev-parse HEAD)
test "$(gh api "repos/$repo/commits/$tag" --jq .sha)" = "$commit" &&
  gh workflow run release-workbench.yml -R "$repo" --ref "$tag" -f publish=true
```

工作流只在 `build` 中构建两个 Linux amd64 OCI 目录。构建器校验前端文件和安装入口依赖，生成的最终镜像按平台清单和配置摘要登记。[发行清单生成器](../scripts/release/workbench_release.py)复核镜像层、角色、入口、源码和版本，将发行身份写入[安装入口模板](../deploy/standalone/install.sh)，再冻结 Compose、安装脚本、同版手册、维护脚本、项目源码、许可、三个镜像的 CycloneDX 清单及 `SHA256SUMS`。[发行说明生成脚本](../scripts/release/workbench_draft.sh)从已验签的清单提取入口摘要，生成只使用该标签下载地址的安装命令。

三张镜像都扫描凭据。扫描器故障或未核准的命中会停止构建，日志只列出文件位置、行号和规则，原始凭据报告不归档。唯一例外是锁定的官方 PostgreSQL 镜像随附的 `/etc/ssl/private/ssl-cert-snakeoil.key`。仅当它是唯一命中、规则为 `private-key` 且原件 SHA-256 与已复核值相同时才接受。该示例密钥公开可得，不能用于服务。[数据库入口](../scripts/operations/workbench_compose/guard.sh)显式使用首装生成的 `/db-access/server.key`。更换镜像后需重新核对。

默认演练在展开并检查 Compose 配置后归档。Actions 的 `workbench.tar` 供发行审核和后续上传使用，内含 OCI 目录、附件和 `batch/review/` 下的原始漏洞报告与 Trivy 版本信息。不能将该归档直接交给 `docker load`。仅构建候选时，工作流不会执行匿名拉取或首装。

在 `workbench-packages` 审核本次运行的 `workbench-运行编号-尝试编号` 归档和摘要。确认通过后，上传任务重新核对归档和 OCI 内容，先预检两个包的目标标签，再按原字节复制到 `ghcr.io/xinbo-liu/lyraflock-workbench` 和 `ghcr.io/xinbo-liu/lyraflock-setup`。同一标签仅接受相同的清单摘要。首次创建时，维护者应分别核对这两个包的所有者、内容与可见性，再明确开放公开读取。不要公开其它包。

### 验收和公开

另一台 GitHub 托管运行器从空的 Docker 凭据目录按摘要拉取三项镜像，检查实际配置，执行真实首装和 HTTPS 登录。通过后，工作流为 `SHA256SUMS` 生成 GitHub 构建来源证明。下载该次运行的 `signed-运行编号-尝试编号` 附件，在独立的空目录内验证。完整提交应从受保护的产品标签独立确认。

```bash
gh attestation verify SHA256SUMS --bundle SHA256SUMS.jsonl --repo "$repo" \
  --signer-workflow "$repo/.github/workflows/release-workbench.yml" \
  --source-digest "$commit" --source-ref "refs/tags/$tag" --deny-self-hosted-runners &&
  sha256sum --strict -c SHA256SUMS
```

按[GitHub 证明核验说明](https://cli.github.com/manual/gh_attestation_verify)核对签名者和来源。签名直接覆盖校验文件，校验文件绑定各附件，发行清单和 Compose 绑定镜像仓库摘要。将同一批附件送往独立验收机，在空目录完成首装、登录、重启、模型任务、备份和同机同版迁移，核对错误凭据与错卷拒绝行为。验收记录须关联实际测试的提交和 `sha256sum SHA256SUMS` 输出。不要把生产凭据或验收主机连接参数传给 GitHub。

验收通过后，仅将本批次的 64 位小写十六进制摘要写入 `workbench-release` 环境密钥 `WORKBENCH_ACCEPTED_SHA256`，再批准该环境。不要把此值设为通用的仓库或组织密钥。

```bash
sha256sum SHA256SUMS | cut -d' ' -f1 | gh secret set WORKBENCH_ACCEPTED_SHA256 -R "$repo" --env workbench-release
```

发布任务检查验收摘要和签名，逐个回读草稿附件并比对原字节，再核对标签指向。公开后，`public-check` 从指定版本的公开地址下载全部附件，核对校验文件和签名包的摘要，先匿名拉取三个镜像，再通过 Compose 安装和登录。

另在没有凭据、镜像、容器和卷的独立引擎上，从空目录复制执行正式发行页的[一键安装命令](#下载和核验已发布的版本)。核对入口下载和验签、Compose 按摘要自动拉取、管理员交互、HTTPS 登录及重启后的数据。保留实际标签、提交、清单摘要和结果。不要把预拉取镜像的工作流记录当作这一步的验收结果。

工作流不会自动设置 `latest`。稳定版通过复测后，维护者才能考虑更新默认推荐入口。预发布版始终使用指定版本链接。

**中断处理**　首次包仍为私有时，匿名拉取会失败。核实并调整这两个包的可见性后，使用 GitHub 的“重新运行失败的作业”，保留已通过的构建。上传响应丢失时先回读远端状态。只有相同标签、提交、校验文件和作者的草稿能补齐缺件，已有附件永不覆盖。已公开版本只重新核验，错误版本需撤下推荐并用新版本重新交付。不要重跑整条流水线来修补已上传的版本。

## 发布与实例边界

源码和制品身份由冻结提交、部署 plan、run 与制品摘要共同确定。既有生产和其他工作台的资源按
[同机实例保护清单](../deploy/OPERATIONS.md#同机实例保护清单)隔离；现场端口、路径、资源身份及
验证证据由受管实例清单保存。

应用数据库首装遵循[应用 PostgreSQL 首装合同](../deploy/APPLICATION_POSTGRES.md)，既有实例的发布与恢复
遵循[部署运维](../deploy/OPERATIONS.md#发布流程)。知识库数据库的精确目录转移范围由
[数据库基线与安装范围](../docs/knowledge_base/contract/specifications/delivery_and_operations.md#数据库基线与安装范围)规定。

应用、知识库与工具目录版本分别读取下述发布身份字段。插件 API 由
[中立插件合同](../src/agent_contracts/plugins/models.py)持有；MCP 协议、实现及结果合同由
[MCP profile](../src/app/infrastructure/plugins/mcp/profile.py)持有。MCP SDK 版本由
[依赖声明](../pyproject.toml)与[依赖锁](../uv.lock)固定，不另建发布版本来源。
职责和依赖方向见[系统架构](../docs/governance/system_architecture.md)及[插件架构与合同](../docs/plugins/README.md)。

## 身份字段

[`current.json`](current.json) 是唯一人工维护的当前发布选择文件，分别选择应用版本、
持久合同、实现引用和工具链；字段按实际变更责任分开，互不自动联动。

各字段及其消费者如下：

- `schema` 固定当前发布身份的字段集合和解析语义；读取器只接受该 Schema 的完整文档。
- `release_version` 标识产品发行版本，供产品标签、运行包、Python 包和存活响应使用。
- `module_versions` 记录账号、上传、OCR、会话的数据结构版本，以及知识库合同和工具目录版本。
  发布清单指定当前使用的知识库技术规范。规范检查只确认所选版本是否匹配。代码实现、配置、部署和实际运行情况是否符合规范，需要分别验证。
- 知识库的模型网关合同
  由 `module_versions.knowledge_base_contract` 间接选择；实际模型 provider 由私有运行配置选择，
  并通过现场调用证据验证，不进入发布身份。
- `toolchain_versions` 约束 Python、Node.js、npm、Go、uv 和 Docker Compose。标准元数据、版本文件、
  本地验证与 CI 从同一组值读取。

[`supply-chain.lock.json`](supply-chain.lock.json) 独立登记外部容器镜像 tag+digest、源码构建工具版本、
宿主 Buildx 版本与平台二进制摘要、专用 BuildKit 镜像身份，以及 GitHub Action 完整提交。
它也锁定工具原归档、原生缓存快照、固定版本 ClamAV 特征库和获准分发的资料快照；工具版本通过
`version_source` 引用已有所有者，快照摘要只绑定实际成员，不复制 Python 或 npm 的依赖版本。
更新 ClamAV 特征库时，先验证官方签名，再核对每份变更文件的版本、Unix 构建时间、字节数和 SHA-256。
在 `signature_databases.clamav` 中更新对应条目，保留未变更文件的记录。按[资产准备说明](../scripts/README.md#知识库组件与构建输入)复核原件。
运行时不会因库龄自动下载新文件或拒绝扫描。系统从 `daily.cvd` 的文件头读取构建时间，若晚于本次扫描的观测时间，就拒绝扫描。扫描证明的有效期另行检查。
这些供应链身份不属于应用发布身份，不由 `sync_identity` 改写；
[`agent_contracts.deployment.supply_chain`](../src/agent_contracts/deployment/supply_chain.py) 统一解析 Schema、允许字段和字面格式，
[`scripts.release.supply_chain`](../scripts/release/supply_chain.py) 再逐项反查 Dockerfile 与 workflow
的真实消费者。

[`deploy/system-packages.lock.json`](../deploy/system-packages.lock.json) 锁定 Python 基础镜像所需的 Alpine、Debian
系统包、官方签名索引及 pip 原件。镜像构建先核验完整闭包，再断网升级系统包并复核 Python
解释器摘要不变。它由 [`deploy.install_system_packages`](../deploy/install_system_packages.py) 统一校验，
通过现有资产模块交付；知识库构建记录同时绑定该锁，不能从在线仓库临时补包。

离线分发的模块、平台和用途由 [`scripts/assets/catalog.toml`](../scripts/assets/catalog.toml) 声明，
现有源锁仍负责输入身份。`lyraflockOfflineDistribution/v2` 产品索引绑定产品版本、精确源码提交、GHCR
输出摘要及附件名称、大小和摘要；根索引不包含自身摘要。产品标签 `v<release_version>` 和 Release
标题从同一发布身份生成，资源作为同一产品发行的组成部分。生成的镜像摘要不写回
被构建源码；正式发布后的不同提交或不同内容必须使用新的产品发行身份，本地候选仍保留独立来源和摘要。

`publish` 必须通过 `--package` 提供至少一个标准 `.tar.gz` 包及同名 `.json` 独立描述，可重复指定
不同运行方式或模块组合。包与描述须绑定同一产品版本和源码提交；归档按固定成员顺序单遍核验，
包内需求同时复用资产原组解析器，所需资源必须出现在本次根索引中。每个包对应一份独立描述，同一变体
只接受一份内容；附件名称从产品与变体身份派生，不带入本机文件名或目录。

发布与 `--dry-run` 都使用所选干净源码、资产根中的锁定工具原归档和打包器的同一成员规则核验来源。
源码树、管理工具、启动器、资源需求及构建配方逐项闭合；同次多包验证共用源码摘要与私有工具展开。
来源核验在临时目录内完成，不复用外部可变工具树；未知成员、同路径改写和自洽重打包均不能凭自报摘要进入发行。
容器包还绑定发行宿主实际 Docker 内容 ID 与构建标签，镜像内部配置和层沿归档内容验证；运行验收仍由部署事务负责。

标准包在源码根通过 `python -B -m scripts.release.standard_package` 构建；命令入口只依赖 Python 3.12.x
标准库，发行宿主要求 Linux amd64。
管理模式随包交付锁定 Python、uv 与管理入口；容器模式另需显式 `--images` 固定镜像身份，并交付实际
镜像归档。构建入口不自动下载缺失原件。所选模块仍由原 catalog 和依赖锁派生，不另写包内依赖表。
依赖规划仅在用途闭包需要时，临时加载资产根中原锁指定的 packaging wheel。
包内 Python 代码按仓库布局声明选取，静态数据由资源所有者、部署配方与选中原锁确定。随包手册覆盖
发行与部署、资源补件、CLI 与配置、TLS 与凭据、数据库与备份，以及运行状态、任务正文与失败恢复，保留这些
操作所需的相对文档引用。文中的源码制备、开发与验证、Windows 本地入口、独立知识库或工作台安装
参考，按各自适用环境从包描述 `source.commit` 对应的源码材料查阅。现场报告、私有环境文件、额外归档
和其他文档不会因被 Git 跟踪或位于源码目录而进入标准包。

容器包构建将本次私有 `docker save` 输出规范化为单镜像归档：仅保留清单引用的配置和层，以及导出中
已有的对应 OCI 引用链。未引用的附属旧配置和 `LayerSources` 不进入包。包内归档的层支持原 tar 或 gzip，
拒绝命名 tag、额外镜像、未绑定成员及其它层压缩格式；有效 image ID 不能替代完整归档核验。
发行校验直接核对已构建归档的配置、层内容与精确成员集，不重新执行 `docker save` 或压缩。
格式校验通过不代表构建或业务验收成功。

可选 `--verification-summary` 只接受同一源码提交的 `lyraflockProductVerification/v1` 正向字段摘要，
以固定名称 `product-verification.json` 进入发行。成功摘要须具备全部必要报告，失败、跳过和覆盖范围按实际记录保留。
摘要说明源码验证，不因此宣称已验收包归档或该平台的实际部署。包归档的内容校验独立进行，
摘要不能补写或改换被验证提交。
原日志、现场报告和未知扩展字段没有该附件入口。

资源选择使用所选源码声明或显式指定的规范产品标签，产品索引须完整声明版本、安装制品和资源身份。
受信交付的冻结产品索引可由 `python -B -m scripts.assets status --index <INDEX>` 直接读取，无需 Git
检出或远端查询。准备仍按原锁核验所选资源输入。

标准包使用同一资产入口的 `status` 或 `prepare --package-root`。包描述为每个平台与模块组合固定一个输入，
每组资源对应一个独立需求文件，源码选择参数仅用于源码模式。`PACKAGE_ROOT` 使用解包根或准备回执中的稳定 release 根。
`PACKAGE_PYTHON` 使用该根下 `deploy/package.json` 的 `management.python` 所指解释器。
`ASSET_ROOT` 与该实例的 `OFFLINE_ASSET_ROOT` 一致，位于程序包目录之外。

```bash
"$PACKAGE_PYTHON" -IBS "$PACKAGE_ROOT/scripts/assets/__main__.py" status \
  --package-root "$PACKAGE_ROOT" --asset-root "$ASSET_ROOT" --index "$PRODUCT_INDEX"
"$PACKAGE_PYTHON" -IBS "$PACKAGE_ROOT/scripts/assets/__main__.py" prepare \
  --package-root "$PACKAGE_ROOT" --asset-root "$ASSET_ROOT" --index "$PRODUCT_INDEX" \
  --source-asset-root "$SOURCE_ASSET_ROOT"
```

`status` 只读观察，不创建索引缓存、查询 Git 或执行工具。首次 `prepare --index` 验证产品与包身份，
保存索引原字节；同一描述的不同索引不会覆盖。此后可省略 `--index`，按同一包描述定位缓存，移除原介质
不改变资源选择。离线导入沿用 `--source-asset-root`、`--source-group` 和 `--source-blob-root`；
仅明确 `--online` 才补齐该发行中的缺件，ORAS 也按包内原锁及同一发行的 bootstrap 附件取得。
`--allow-download` 则只允许原锁中明确的上游来源，与 `--online` 互斥。已有损坏原件停止处理，不自动重下覆盖。

发布器以根索引摘要绑定草稿意图，分页核对完整附件集合与原字节；正式发布后再次回读同一 Release、
源码标签和全部附件。同一产品版本的发布进程须共用协调资产根，版本锁由进程持有，退出后自动释放。
中断草稿只补齐缺失的同身份成员；只有同一意图下带目标摘要标签的空上传占位可以重新核验后清理。
已发布的相同内容只读复核，异源码、异成员或异字节均停止，不补写正式发行。

创建或发布响应丢失时按同一对象回读结果。已经观察到正式发布、但后续下载或资源核验不可达时返回
`published_verification_pending`；最终状态无法观察时返回 `publication_unconfirmed`。两者重试都先读取
现有对象，不另建发行。准备、增量更新和发布命令见
[统一资产入口](../scripts/README.md#离线资产准备与私有分发)。

归档附件按稳定文件句柄分块上传，发送期间核对固定大小和摘要；下载核验逐块计算摘要，
不把完整运行包或全部附件保留在内存。GitHub Release 每个附件须小于 2 GiB，单次发行含根索引
最多 1,000 个附件，遵循 [GitHub 附件配额](https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases#storage-and-bandwidth-quotas)；
标准包的本地交付预算独立于该渠道限制。

资源上传与产品标签创建只在同一版本锁内的草稿分支执行。发布器先从本地已核原件冻结 manifest
和固定摘要，再核对远端发行意图；已正式发布的版本直接进入只读复核，不先上传资源。
OCI 产品标签由 `v<release_version>` 和平台、模块身份的完整摘要派生，已有异摘要标签不会被覆盖；
实际消费始终使用根索引中的 `@sha256:` 引用。完成前同时核对原 manifest、全部必需 blob 和产品标签，
同一阶段内共享 blob 只核对一次。正式发行缺失必需内容时停止，不能通过重试补写修复。

宿主工作台安装使用 `toolchain/caddy` 中的官方 Linux 发行归档，版本引用同一 `source_tools.caddy`，
归档地址、大小与 SHA-256 由供应链锁登记。安装器核对官方构建元数据；原归档及其扫描报告随资产交付。
Gateway 镜像继续消费下述项目 Go 构建输入，两种用途各自保存来源和构建身份。

清单只允许选择仓库中已经登记且通过结构验证的实现引用。Schema、持久格式和协议的行为合同仍由各责任
模块拥有；发布身份只选择它们的所属版本，不在此复制子合同、失败语义或验证证据。

## Go 模块缓存的锁定与保存

Gateway 缓存包含锁定 Caddy 的原始 `go.mod`、`go.sum`、Go 文件代理数据和官方校验记录。
[`deploy/gateway/go.mod`](../deploy/gateway/go.mod) 和 [`go.sum`](../deploy/gateway/go.sum) 是项目构建的
直接依赖与传递依赖锁，用于修复 Caddy 发布版本仍携带的适用漏洞；它们和缓存摘要共同形成资产输入身份。
`native_tools.caddy` 的清单摘要绑定全部成员；资产准备只能接收匹配该摘要的原件。
缺失的原件应先从保存目录或分发制品恢复，不能用新下载的内容替换同一输入身份。

构建从已认证模块复制官方入口到临时消费模块，核对项目 Go 锁中的 Caddy 版本与供应链选择相等，
再以只读依赖模式编译。Caddy 作为版本化依赖
保留在二进制中，供其版本命令识别；不通过链接参数填入版本字符串。

需要重新制备时，使用当前锁定的 Go 构建镜像与 Gateway Dockerfile 的构建阶段，在独立目录取得缓存。
下载使用明确的模块代理，并保持 `GOSUMDB=sum.golang.org` 的官方签名验证。先按项目 Go 锁下载完整闭包；
需要升级时更新这两份标准 Go 锁并审查实际模块图。快照只保存原模块文件、
`cache/download` 文件及其大小和 SHA-256，不分发进程协调用的 `.lock` 文件，也不保存编译缓存。
制备后的材料须在空模块缓存、空编译缓存、只读输入及 `--network none` 条件下完成相同构建，核对
Caddy 版本与模块构建信息，再将新清单摘要写入供应链锁；工具版本、构建镜像摘要和依赖校验不得因此放宽。

更新后的快照通过 `assets prepare --module backend/gateway-build --source-group
backend/gateway-build=<SNAPSHOT_ROOT>` 导入持久资产根，并由该入口重新核验完整成员。
锁、清单、快照及禁网构建证据须成套保存；源码只提交锁和操作说明，缓存原件与证据保存在仓库外。
临时实例回收时保留这份持久构建输入。分发制品的发布是独立操作，不能以本地准备成功声称已发布。

## 联网安全准出

维护与发布阶段保留 OSV-Scanner、Trivy 和 govulncheck 的版本、漏洞库时间、原始报告以及逐项适用性判断。
OSV-Scanner 检查 Python/npm 锁和 Docling 独立闭包；Trivy 检查实际发行镜像；govulncheck 检查实际构建的
Caddy 二进制。JSON 模式的成功退出不代表没有漏洞，必须解析报告中的 finding 及其模块、包、函数命中。
已修复的依赖重新生成锁和制品，并保存复扫报告；不通过删减扫描输入或过滤原始报告制造安全结论。

当前固定的 Python 版本是明确保留的安全例外，应随发行披露其已知风险。共享主机设施只审计。
第三方组件尽量选择支持当前消费者的最新稳定版本，保留经官方来源及摘要认证的原始制品；不为清空
扫描结果而自行修改或重编官方制品。第三方制品不以零漏洞为准出条件，残余漏洞须记录实际版本、摘要、
上游修复状态及适用性；尚无证据的项目明确保留为待判定，不标为安全或过滤原始报告。
项目自身的正常构建仍消费锁定原件；缓存越界写入、摘要不匹配及必需验收失败必须修复后才能交付。
联网漏洞查询只属于维护与发布，不进入离线构建和常规测试。

## 派生结果

`uv run python -B -m scripts.release.sync_identity --write` 从上述身份生成：

- `src/agent_contracts/release_identity.py` 中的应用发布身份、模块版本、实现引用及 PostgreSQL Schema 名称常量；
- `pyproject.toml` 中的应用版本和 Python 工具链约束；
- `frontend/package.json` 和 `frontend/package-lock.json` 中的 Node 与 npm 元数据。
- `.python-version` 中的 Python 运行时版本。

用 `--check` 比较这些派生结果。应用版本变更后，还需用锁定的 uv 核对并按需更新 [uv.lock](../uv.lock) 中的项目版本，检查是否夹带无关依赖变动。再按[文档维护约定](../docs/governance/writing_conventions.md#按改动选择检查)同步并检查配置参考中的应用版本。这两项由各自工具维护。

工作台接口与类型另由[路由同步器](../scripts/contracts/sync_business_workbench_openapi.py)和前端类型生成脚本核对。应用升级时，按各自的变化决定是否更新接口、存储、知识库合同和工具链。

## 局部格式与密码域

JSON 记录格式、备份二进制格式、墓碑账本、storage-generation 状态文件、公开面策略文件、
幂等键和 token 托管域都由各自唯一的读写器或校验器拥有。它们不是运行实现的选择项，不进入
`current.json`；跨部署边界使用的局部合同可由既有 release 输入目录绑定内容摘要，但不因此成为
第二个发布选择来源。

下表登记责任位置而不复述具体值：

| 局部合同                                   | 唯一责任位置                                                                                                                                                                                   | 当前验证责任                                                                     |
|--------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|----------------------------------------------------------------------------------|
| 会话持久 JSON 记录                         | [`conversation/durable_json.py`](../src/app/application/conversation/durable_json.py)                                                                                                          | 统一版本、kind、编码与记录读取；提交和存储边界分别校验业务一致性与类型化 payload |
| PostgreSQL 备份、恢复回执与墓碑账本        | [`postgres_backup/service.py`](../src/app/infrastructure/storage/postgres_backup/service.py)、[`recovery/tombstone_ledger.py`](../src/app/infrastructure/storage/recovery/tombstone_ledger.py) | 校验头、认证标签、回执、账本与防复活证据                                         |
| storage-generation 状态、清单、锁与 CAS 域 | [`storage_generation/models.py`](../scripts/operations/storage_generation/models.py)、[`persistence.py`](../scripts/operations/storage_generation/persistence.py)                              | 严格模型、内容摘要、revision CAS 与原子发布                                      |
| 角色镜像运行源码清单                       | [`backend_runtime_source.py`](../scripts/operations/runtime/backend_runtime_source.py)                                                                                                         | 校验源码闭包、入口集合与清单摘要                                                 |
| 公开面策略                                 | [`public_surface_policy.json`](../scripts/governance/policies/public_surface_policy.json)、[`public_surface_policy.py`](../scripts/governance/public_surface_policy.py)                        | 严格字段与路由闭包；plan 和活动合同绑定摘要                                      |
| 工作台操作范围                             | [workbench_operations.py](../src/agent_contracts/workbench_operations.py)                                                                                                                      | 登记基础操作的权限名称与审计标识                                                 |

第三方包版本由各生态依赖锁文件管理；外部容器镜像、源码构建工具、Buildx/BuildKit 和 GitHub
Action 身份由 `supply-chain.lock.json` 管理；协议标准版本属于相应冻结契约。这些事实均不属于项目
发布身份。
部署 plan、run、索引和候选证据由控制面按对应机器 Schema 写入，不以手工模板另建版本或状态事实。
工作台路径中的 `/v1` 表示接口版本。更新应用版本不会自动改变已有请求和响应的语义。

## 已登记输入与冻结历史

公开面策略是 plan 的必需 release 输入，并参与活动合同摘要。恢复登记 release 时，控制面逐项核对
当前输入规格要求的摘要。原始输入必须位于快照清单登记的规范路径，为普通无链接文件，且内容摘要与
快照清单和 plan 一致；缺失或不一致的输入不得用于恢复。运行策略与拓扑从同一 release 的已核验实例
材料读取。

冻结目标及其版本校验器保存形成时身份，不随 `current.json` 改写。当前文档树只保留活动说明和仍需
独立审计的归档，其他历史通过 Git 查询。稳定冻结治理入口由同步器选择一个已存在版本；运行时操作
目录不按发布版本复制。

## 验证入口

```powershell
uv run python -B -m scripts.release.sync_identity --check
uv run python -B -m scripts.release.supply_chain --check
```

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- [current.json](current.json) — 声明当前发布版本、模块实现与工具链身份，供发布同步器、构建和运行时一致性校验消费。
- [supply-chain.lock.json](supply-chain.lock.json) — 锁定容器镜像、源码工具、部署工具和 GitHub Actions 身份，供供应链检查与可复现构建消费。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
