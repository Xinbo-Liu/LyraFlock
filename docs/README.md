# LyraFlock 文档

第一次使用 LyraFlock，先选一个智能体，让它帮你完成一项日常工作。熟悉工作台后，可以创建自己的智能体，或让多个智能体分工协作。

<p align="center">
  <a href="product-preview/README.md"><img src="readme/preview.svg" width="134" height="48" alt="产品预览"></a>
  <a href="getting_started.md"><img src="readme/guide.svg" width="134" height="48" alt="用户指南"></a>
  <a href="../deploy/README.md"><img src="readme/deploy.svg" width="134" height="48" alt="部署指南"></a>
</p>

## 使用智能体

- **完成第一项任务**　[选择智能体并开始对话](getting_started.md#发出第一条消息)。在[任务中心](getting_started.md#查看任务与补充信息)里，你可以查看进度、回答智能体的追问，也可以在断线后找到原来的任务。
- **创建专属智能体**　每次都要交代同一套要求时，可以[创建自己的智能体](getting_started.md#创建自己的智能体)，把职责和指令保存下来。试用满意后再发布。如果希望同事也能使用，请先了解[谁可以发布共享智能体](module_design/agent_management.md#创建管理和使用是三次判断)。
- **安排分工**　[让多个智能体协作](getting_started.md#让多个智能体协作)时，你可以手动安排步骤，也可以让系统先拟定计划。修改任务要求前，先看看[哪些步骤会重新执行](module_design/collaboration.md#选择性重算)。

## 管理站点

在 Linux amd64 主机上试用时，根据已有环境和交付文件选择一种方式。

- **Docker Compose**　从[在线一键安装](../deploy/standalone/README.md#在线一键安装)或[手动与离线安装](../deploy/standalone/README.md#手动下载与离线安装)开始，登录后[接入文本模型](../deploy/standalone/README.md#可选接入首个文本模型)。迁移时请保留[原容器和完整卷组](../deploy/standalone/README.md#加密备份与同机迁移)。
- **原生单机包**　按照指南[完成安装并首次登录](../deploy/quickstart.md#从空目录登录)，再[接入文本服务](../deploy/quickstart.md#接入第一个文本服务)。备份和恢复时，请使用[同一构建版本的单机包](../deploy/quickstart.md#停机备份和同版恢复)。

为团队部署时，请使用[受管工作台](../deploy/workbench_host/README.md#安装与日常使用)。先配置[成员与组织权限](governance/identity_scope_material_flow.md)，再检查[智能体发布状态](module_design/agent_management.md#草稿试用与发布)，并[验证团队需要的功能](governance/capabilities.md)。日常维护和故障排查请参阅[运维手册](../deploy/OPERATIONS.md)。

## 按需扩展能力

- [接入外部工具](plugins/mcp-operations.md#在工作台登记和复验) · [工具授权与执行](module_design/tools.md) · [服务与数据去向](governance/capabilities.md#模型与资料去向)
- [查看附件原文](getting_started.md#提问并查看原文) · [表格与图片示例](examples/README.md) · [在不同对话中使用同一份资料](getting_started.md#下次对话还要用这份资料) · [图像理解与 OCR](module_design/ocr.md)

## 开发与维护

想了解一次请求经过哪些模块，可以先看[系统架构](governance/system_architecture.md)，再读[请求执行流程](architecture/execution_flow.md)。准备动手修改时，[开发入门](development/first_change.md)会带你改一处界面文案。也可以[按改动类型查找相关代码和测试](development/changes.md)。

[贡献指南](../CONTRIBUTING.md) · [源码制包](development/workbench_package.md) · [命令参考](governance/operator_cli/command-reference.md) · [配置参考](governance/configuration_reference.md) · [核心模块](#核心模块) · [项目首页](../README.md)

## 按问题阅读

- 为什么在广场能找到某个智能体，安排协作时却选不到？先确认[当前发布的是哪个版本](module_design/agent_management.md)，再看该版本[允许的协作方式](getting_started.md#让多个智能体协作)。如果使用自动规划，还要看[系统如何筛选候选智能体](module_design/planning.md#谁能成为候选)。

- 发送一条消息后，系统如何处理？[总体架构](governance/system_architecture.md)说明各个模块如何配合，[请求处理流程](architecture/execution_flow.md)介绍每个步骤，[设计取舍](architecture/decisions.md)解释这样安排的原因。
- 为什么不同用户能看到的操作不同？请对照[界面约定](../src/business_workbench/interaction.md)、[同源接口](../src/business_workbench/openapi.json)和[平台数据契约](../contracts/README.md)，了解系统如何决定显示哪些操作。
- 任务为什么停下了？先看[执行状态](module_design/task_execution.md)，再确认是否还在等待[其他步骤的结果](module_design/collaboration.md)。如果执行中断，请查看[恢复条件](governance/message_execution_recovery.md)，或[检查服务是否正常](governance/readiness_and_errors.md)。
- 哪个模块负责读写某个字段？先在[数据库设计](database_design/overview.md)里找到对应的数据表，再查[对象字典](database_descriptions/README.md)中的字段定义和读写位置。
- 修改一处代码会影响哪些地方？从[十种修改与排障路径](development/changes.md)中找到相近的情形，再查看相关的[源码](../src/README.md)和[测试](../tests/README.md)。

## 核心模块

<details>
<summary>查看 13 个模块、业务流程与对应源码</summary>

### 理解系统与修改实现

1. [M01 用户与组织](module_design/identity.md) · [M02 智能体管理](module_design/agent_management.md) · [M03 会话与附件](module_design/conversation.md)
2. [M04 任务执行](module_design/task_execution.md) · [M05 多智能体协作](module_design/collaboration.md) · [M06 自动规划](module_design/planning.md)
3. [M07 知识与引用](module_design/knowledge.md) · [M08 模型网关](module_design/model_gateway.md) · [M09 插件及 MCP](module_design/tools.md)
4. [M10 OCR 与图像理解](module_design/ocr.md) · [M11 文件与存储](module_design/storage.md) · [M12 前端工作台](frontend/workbench.md) · [M13 运行保障](module_design/operations.md)

要了解服务如何启动和组装，可以先看[应用各模块的职责](../src/app/README.md)，再看[组件如何连接](../src/app/composition/README.md)以及[如何加载配置](../src/app/settings/README.md)。收到消息后，[会话用例](../src/app/application/conversation/README.md)负责处理消息，[执行核心](../src/agent_runtime/README.md)负责安排每轮执行和工具调用。

[知识库概览](knowledge_base/README.md)介绍资料从导入到检索的过程。稳定的接口和行为要求见[知识库技术规范](knowledge_base/contract/README.md)。想了解如何找到原文，请读[查询与回答](knowledge_base/contract/specifications/query_and_answers.md#消息能力与应用接入)。文件能提取哪些文字、图片有哪些限制，请读[导入与构建](knowledge_base/contract/specifications/import_and_build.md#完整性计数-completenesscountset)。具体支持哪些功能，还取决于[知识库实现](../src/knowledge_base/README.md)和部署配置。

了解模型接入和配置何时生效，请看[模型网关实现](../src/model_gateway/README.md)和[模型配置版本](governance/model_configuration.md)。排查运行环境问题时，可查阅[插件资源](plugins/README.md#配置与资源生命周期)和[时间校准](governance/message_execution_recovery.md#时间校准上下文)。批量图片识别和引擎配置见 [OCR 专题](plugins/ocr/README.md) 与[宿主插件](../src/internal_plugins/README.md)。

</details>

<details>
<summary>查看部署、配置、数据安全与排障参考</summary>

### 接入、安装与运行

- [工作台说明](../src/business_workbench/README.md) · [部署入口](../deploy/README.md) · [运行维护](../deploy/OPERATIONS.md) · [源码与离线交付](governance/source_bundle_delivery.md)
- [管理命令架构](governance/operator_cli/architecture.md)介绍命令怎样执行。需要查参数、权限或示例时，请看[命令参考](governance/operator_cli/command-reference.md)。要确定哪些配置由管理员填写、哪些由系统生成，请查[运行配置参考](governance/configuration_reference.md)。
- [客户端 TLS](../deploy/edge_security/CLIENT_TLS.md) · [证书与凭据轮换](governance/credential_rotation.md)

### 数据安全、排障与验收

- [身份和资料授权](governance/identity_scope_material_flow.md) · [数据生命周期](governance/data_lifecycle.md) · [存储治理](../src/app/infrastructure/storage/README.md) · [存储代次操作](governance/storage_generation_operations.md)
- [就绪、错误与事件流](governance/readiness_and_errors.md) · [测试选择](../tests/README.md) · [控制验证矩阵](governance/control_verification_matrix.md) · [残余风险](governance/residual_risks.md)

</details>

## 生命周期与维护方式

各设计文档说明系统目前如何工作，以及修改一处实现可能影响哪些模块。示例数据均为虚构，实际部署仍需单独验收。知识库技术规范随发布清单独立维护。要了解历史变更，请查阅 Git 记录。

## 维护规则

修改前请阅读[文档维护约定](governance/writing_conventions.md#生命周期与维护方式)，了解哪些内容可以直接编辑、哪些由工具生成，以及哪些规范已冻结。以下目录由工具根据仓库内容自动生成。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[architecture/](architecture)**
  - [decisions.md](architecture/decisions.md) — 这里说明系统为何分开存储不同类型的数据、如何选择智能体版本，以及协作依赖、模型能力和运行时权限如何影响一次任务。
  - [execution\_flow.md](architecture/execution_flow.md) — 用户发送消息后，系统先找到对应的会话，确定可用的智能体版本，再接收请求并创建任务。执行期间，智能体可以调用模型和工具，向用户追问，或返回结果。客户端重新连接后，可以从任务记录中找回进度。
- **[database\_descriptions/](database_descriptions/README.md)** — 数据库对象说明
- **[database\_design/](database_design)**
  - [accounts.md](database_design/accounts.md) — 账号换了组织，旧会话还能打开吗？这里说明登录凭据、组织关系和浏览器会话分别存在哪里，以及系统如何记录账号撤销、审计事件和登录限制。
  - [agents.md](database_design/agents.md) — 保存草稿、发布版本和在对话中选用智能体，分别会改动哪些记录？下面用同一个例子说明角色标识、版本号、编辑修订号和用户偏好的区别。
  - [collaboration.md](database_design/collaboration.md) — 系统把自动生成的计划保存在哪里？从一份计划对应的协作组开始，可以查到每个分支的执行记录、步骤之间的依赖关系，以及哪些步骤已提交、哪些可以重新执行。
  - [conversations.md](database_design/conversations.md) — 当同一条消息被多次提交、用户重新打开旧会话或删除对话时，系统如何判断该处理哪些数据？可以从原消息开始，依次查看附件、请求键以及消息关联的任务。
  - [files\_and\_ocr.md](database_design/files_and_ocr.md) — 文件上传后由谁保管？识别失败后能重试哪张图片？下面分别从上传租约、规范包、识别批次、单张图片和每次尝试的记录中查找答案，并说明何时可以回收文件。
  - [json\_contracts.md](database_design/json_contracts.md) — 本文用可以直接解析的示例说明智能体配置、任务、模型、协作、规划、引用和工具调用数据的读写规则。
  - [knowledge.md](database_design/knowledge.md) — 一条知识库引用是怎样关联到原始资料的？从资料来源和文件出发，可以查到对应的知识版本、构建记录和证据单元。目录标识、访问权限和索引位置分别解决不同的问题。
  - [knowledge\_control.md](database_design/knowledge_control.md) — 资料从确认到发布，之后又经历评测、治理或清理。这里逐项说明谁负责提交各阶段的结果，以及如何从记录中判断进度。
  - [operations.md](database_design/operations.md) — 排查数据库是否连对、结构是否匹配，或恢复后的数据能否投入使用时，请查看实例标识、结构指纹、存储代次和治理进度。下文也列出了同版本恢复需要保留的记录。
  - [overview.md](database_design/overview.md) — 要查字段含义和数据库约束，请看对象字典。要了解哪些模块可以读写数据、修改一条记录会影响什么，以及何时可以清理数据，请从本组设计文档开始。
  - [tasks.md](database_design/tasks.md) — 排查任务为何停下、哪个执行进程仍持有租约，或谁先提交了结果时，请结合任务当前记录、历史轮次、步骤和事件流游标查看。这里也说明了执行额度如何记录。
  - [vector\_storage.md](database_design/vector_storage.md) — 构建时写入的向量，怎样对应到查询时读出的原文？下面沿 Qdrant 集合、向量、数据点和内容对象的关联，说明如何检查不同存储系统中的记录是否一致。
- **[development/](development)**
  - [changes.md](development/changes.md) — 如果要调整内置角色，请从新增智能体开始。要改变任务失败后的处理方式，请看任务重试。第一次改前端，可以先试试修改菜单文案。下面十个例子分别列出相关代码、可能受影响的数据以及何时可以恢复。
  - [first\_change.md](development/first_change.md) — 这项练习只改一处附件菜单文案。完成后，菜单、粘贴失败提示和拖放失败提示应该使用一致的说法。做练习只需 Git、Node.js 和 npm。要完整构建项目，还需要 Python 和 uv。
  - [workbench\_package.md](development/workbench_package.md) — 本文介绍怎样从源码构建 Linux 单机包。已经拿到可信安装包的用户可直接按安装指南操作，试用的主机无需准备编译工具或下载依赖。
- **[examples/](examples/README.md)** — 澄湖图书馆练习
- **[frontend/](frontend)**
  - [citation.png](frontend/citation.png) — 展示入门练习中脚注对应的 PDF 摘录与原文位置。
  - [workbench.md](frontend/workbench.md) — 从工作台上的具体操作出发，可以找到对应的前端组件和同源接口。本文说明切换账号后界面如何变化，以及怎样恢复草稿、同时运行的任务和回答正文的订阅。
  - [workbench.png](frontend/workbench.png) — 展示普通成员首次打开工作台时的导航、消息输入区和常用智能体入口。
- **[governance/](governance)**
  - **[operator\_cli/](governance/operator_cli/README.md)** — LyraFlock Operator CLI
  - [capabilities.md](governance/capabilities.md) — 先用普通成员的账号，选择一个已发布的智能体，试着让它完成一项纯文本任务。然后按团队需要启用协作、工具或资料访问功能。管理员添加服务后，成员还需要相应的组织权限，以及使用智能体和相关资源的权限。
  - [configuration\_reference.md](governance/configuration_reference.md) — 应用运行配置完整参考
  - [control\_verification\_matrix.md](governance/control_verification_matrix.md) — 如果要修改某项安全或运行规则，请先在表中找到相应的风险，再查看哪些控制措施和测试会受影响。判断测试结果是否适用于当前环境时，也要看它实际覆盖了哪些条件。
  - [credential\_rotation.md](governance/credential_rotation.md) — 各类生产证书和凭据需要分别轮换。下文列出了准备、演练和正式切换的顺序。控制面只能查询证书状态和凭据文件的元数据，查询本身不会更换证书或凭据。执行变更前，请取得相应授权，并保留回退所需的文件。变更后由各责任方分别验收。
  - [data\_lifecycle.md](governance/data_lifecycle.md) — 认证信息、会话记录、模型和插件策略、审计记录、备份及 Secret 如何保存、隔离和销毁？本文按数据类型列出责任方和隔离键，方便开发和运维人员在调整 Schema、清理规则或恢复流程前，查明哪些已保存的数据会受影响，以及如何防止已删除或已撤销的数据重新可用。
  - [evaluation\_postgres\_staging.md](governance/evaluation_postgres_staging.md) — 系统将正式评测结果写入知识库。评测时产生的会话、消息和任务只放在暂存库中，不得纳入长期档案或 PostgreSQL 全量备份。宿主机执行和恢复评测时共用登记记录、独占锁和清理程序。开发阶段的校准只能验证检索流程。正式评测前，还要单独确认暂存库已部署并可正常使用。
  - [identity\_scope\_material\_flow.md](governance/identity_scope_material_flow.md) — 用户能登录站点，能选择某个智能体，还能让它读取一份特定的资料吗？这三项操作分别需要账号、智能体和资料的访问权限。系统在每次操作时都会根据当时的授权作出判断。
  - [instance-configuration.md](governance/instance-configuration.md) — 工作台能连接哪些服务、各个模型用来做什么、哪个节点负责运行服务，都由下面三份实例配置文件决定。
  - [message\_execution\_recovery.md](governance/message_execution_recovery.md) — 消息已被接收、工具已执行完毕、任务目标已达成，分别对应不同的进展。遇到超时或断线，请保留原请求标识，先查系统是否已接收这条消息，再看对应轮次的最终结果，避免重复提交。
  - [model\_configuration.md](governance/model_configuration.md) — 先在实例中登记模型服务及其支持的功能，再打开「管理与设置 → 模型配置」选择模型。系统接收新任务时会记录所用模型及其配置版本。此后即使更换默认模型，已经接收的任务仍使用原来的配置。
  - [postgres\_operations.md](governance/postgres_operations.md) — 工作台使用 PostgreSQL 保存应用运行数据。每个实例独占自己的数据库、角色、数据目录和治理账本。初次安装应用时，系统按当前表结构初始化空库。知识库的控制记录和资料目录保存在另外一个独立的 PostgreSQL 实例中。
  - [readiness\_and\_errors.md](governance/readiness_and_errors.md) — 进程无法启动、服务暂时不能接收请求、单次请求返回 HTTP 或 SSE 错误，需要分别排查。维护路由和服务组装代码时，请先查看请求的 Trace 标识怎样传递，再根据原因码和状态码，判断哪些检查只影响部分功能，哪些会让整个服务进入 not\_ready 状态。
  - [residual\_risks.md](governance/residual_risks.md) — 应用能启动、用户能访问站点、存储能切换、上游服务能正常响应，都要分别验证。下表说明哪些风险可以通过仓库内的检查发现，哪些还要在实际部署环境中验证。
  - [source\_bundle\_delivery.md](governance/source_bundle_delivery.md) — 部署控制面会从可信的 Git 工作树中记录完整提交标识、提交时间、受版本控制的文件清单和内容摘要。可以直接使用经过验证的独立工作树。如果需要在离线环境间传递源码，请按下文制作和使用 Git bundle。准备好源码后，还需单独执行实例发布操作。
  - [storage\_generation\_operations.md](governance/storage_generation_operations.md) — 应用的各个 Schema 共用一个 PostgreSQL 数据库。生产环境和工作台各自使用独立的数据库实例、凭据和 PGDATA。发布一个存储代次时，系统会一起记录数据库实例标识、结构目录、数据来源和治理记录，以便日后确认它们是否属于同一代。命令、状态及回执定义见宿主代次控制。
  - [system\_architecture.md](governance/system_architecture.md) — LyraFlock 是面向个人与团队的自托管智能体平台。用户在工作台选择智能体、发起对话、安排协作和跟踪任务。浏览器与 FastAPI 接口使用同一个站点。应用服务接收并调度任务，智能体运行时负责调用模型和工具、返回结果。每个实例管理自己的账号、组织和权限，外部服务的凭据保存在服务端。
  - [writing\_conventions.md](governance/writing_conventions.md) — 先在技术文档入口找到维护这条规则的页面，再根据改动类型选择检查方法，确认应当修改正文还是重新生成文档。如果内部重构没有影响用户操作、维护方式或生成来源，可以保留现有说明。
- **[knowledge\_base/](knowledge_base/README.md)** — 知识库文档
- **[module\_design/](module_design)**
  - [agent\_management.md](module_design/agent_management.md) — 智能体可以归个人、组织或平台管理。用户能看到哪个版本，取决于目录和发布状态。执行任务时，系统还会检查当时的权限。下文说明保存草稿、试用、发布和切换版本分别会改动哪些记录。要在工作台上实际操作，请看创建自己的智能体。
  - [collaboration.md](module_design/collaboration.md) — 多个智能体一起工作时，先确定谁负责哪一步、每一步要用哪一版结果。明确这些依赖关系后，就能判断哪些工作可以同时进行，某一步失败时又要重做哪些工作。工作台的操作方法见手动编排与自动协作。
  - [conversation.md](module_design/conversation.md) — 一段会话可以包含多项任务。会话保留对话上下文，每项任务记录自己的执行过程。用户回答智能体的追问时，回复要送回正在等待的那一轮。切换智能体后，新消息和旧任务可能使用不同版本。排查问题时，先判断这次输入是新任务、对追问的回复，还是重发的原请求。
  - [identity.md](module_design/identity.md) — 登录只能确认用户是谁。用户能做什么，还取决于所在组织和账号权限。系统会在选择智能体、试用版本、执行任务和读取原文件时分别检查权限。用户调岗、账号停用或权限被撤销后，后续操作按变更后的授权判断。
  - [knowledge.md](module_design/knowledge.md) — 想知道智能体的回答依据哪份资料？先看文件的哪个版本已发布，再查本轮能访问哪些资料、检索到了哪些内容，以及系统如何处理冲突并标注引用。打开历史回答中的原文时，系统会重新检查当前权限。如果文件只用于一条消息，请先看会话附件的读取条件。
  - [model\_gateway.md](module_design/model_gateway.md) — 任务失败时，先找出它实际调用的模型，再查当时启用了哪些功能。文本生成、工具调用和自动规划各有不同的条件。切换默认模型不会改变已有任务保存的配置。下文按协议、模型能力、配置快照和共享容量介绍排查方法。
  - [ocr.md](module_design/ocr.md) — 想知道图片里有什么，可以在对话中向智能体提问，这需要视觉服务。要从一批图片里提取文字或表格，请打开「图像识别」使用 OCR。两种操作接收的输入、保留的历史记录和失败处理方式各不相同。下文也说明何时可以重试、何时会回收原图。
  - [operations.md](module_design/operations.md) — 遇到故障时，先看进程是否仍在运行、站点能否接收请求，再查具体任务的结果。异常重启后，请用原请求和已保存的回执确认外部操作是否执行，再决定如何恢复。使用备份恢复时，必须满足同一构建版本的恢复条件。
  - [planning.md](module_design/planning.md) — 自动规划会根据任务目标和可用的智能体提出分工建议。如果信息不足，系统可能先追问，也可能建议你手动安排。服务端会检查每个智能体能否参与、输入是否齐全、步骤之间的依赖是否有效。开始执行时，还会再次检查权限。如果想先看看分工，请在协作窗口选择「仅生成计划」。
  - [storage.md](module_design/storage.md) — 同一份文件可以随消息发送、导入团队知识库，或提交给图像识别服务。排查文件访问问题时，先确认由哪个功能接收了文件，再分别检查原文件、暂存文件、预览和下载的访问权限，以及由谁负责清理。文件已保存，并不意味着智能体已经获准读取。
  - [task\_execution.md](module_design/task_execution.md) — 用任务标识找到当前状态，再查看每一轮的步骤记录，就能了解模型和工具的调用过程，以及任务为何暂停。需要补充信息时，请在原任务中回复。对于协作任务，还要检查前面各步的结果和依赖这些结果的后续步骤。
  - [tools.md](module_design/tools.md) — 智能体调用外部工具前，系统会检查主机上登记的工具、实例策略、任务授权和模型能力。排查一次调用时，应当分别确认请求有没有发出、外部服务有没有返回结果，以及任务有没有采用这个结果。无法确定外部操作是否成功时，请先向服务方查询。
- **[plugins/](plugins/README.md)** — 插件架构与接口约定
- **[product-preview/](product-preview/README.md)** — LyraFlock 产品预览
- **[readme/](readme)**
  - [deploy.svg](readme/deploy.svg) — 从项目首页进入单机与团队部署指南。
  - [docs.svg](readme/docs.svg) — 从项目首页进入按使用、管理和开发组织的文档中心。
  - [guide.svg](readme/guide.svg) — 从项目首页进入智能体选择、创建与任务协作指南。
  - [header.svg](readme/header.svg) — 保留 LyraFlock 标志与星轨，展示面向个人与团队的自托管智能体平台定位。
  - [preview.svg](readme/preview.svg) — 为项目首页和文档中心提供产品预览入口。
  - [source-preview.svg](readme/source-preview.svg) — 用虚构资料展示智能体引用摘录与 PDF 原页的核对方式。
  - [start.svg](readme/start.svg) — 从项目首页跳到快速开始，选择使用已有站点或自行部署。
- **[tools/](tools/README.md)** — 工具定义与管理
- [getting\_started.md](getting_started.md) — 先请智能体把一段工作安排整理成待办清单，再查看它的回答。如果经常要做这项工作，你还可以把整理要求保存到自己的智能体中。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
