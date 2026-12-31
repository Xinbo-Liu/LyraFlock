# agent_contracts 中立契约层

哪些值对象和接口应该由应用、网关与基础设施共用？这里列出各层都能依赖的定义，并说明修改这些定义后，
怎样检查模块之间的依赖关系。新增数据传输对象（DTO）时，可以据此判断它适合放在本包还是具体的实现模块中。

## 职责

保存跨边界稳定 DTO、枚举、安全引用、可信身份摘要、工具调用结构及不含实现的窄 Protocol，
并提供无业务依赖的 JSON、安全与异步控制流原语。
当前发布身份常量也从本包输出，但其维护来源是 `release/current.json`。

## 输入与输出

值对象与端口在各边界之间传递安全引用、不可变身份摘要和业务中立值，不承载资源句柄或运行时服务。
基础原语只处理调用方明确交入的文本、异常、协程与任务，不读取环境或取得业务资源。

## 允许依赖

运行时仅依赖 Python 标准库和本包内模块。`runtime.native_model` 定义原生消息、工具、请求与完整
助手轮次，供执行核心、模型网关和 `runtime.model` 的提供方调用合同共同使用。
`foundation.visual_index` 的不可变识别回执同时供宿主 launcher、broker 和应用使用；构造与 JSON 恢复
共用字段、位置和帧预算校验，关闭 site-packages 的隔离入口也能直接处理回执。

HTTP JSON 响应的公开错误码由 [errors.py](errors.py) 维护。日志终态级别和机器关系由
`observability.http` 维护，`http_envelope` 核完整诊断外层、安全异常及 HTTP/操作事实；
`service_logs` 核 Caddy 完整安全日志并解析知识环境启动故障。`runtime_logs` 将这些已核元数据
投影为工作台的不可变 DTO，不引入知识领域的任务枚举，也不以显示投影证明原始日志没有正文。

## 合同包的依赖方向

执行核心、应用服务、具体 adapter、Gateway 和组合根可引用本包的合同。依赖须保持单向，包内合同独立于这些调用方、FastAPI、环境变量和数据库。

## 关键流程

组合根和上层模块按职责引用稳定数据、结构化端口与基础原语：

- Protocol 声明调用签名，由实现方提供相应服务。
- `foundation/exceptions.py` 提供任务创建、硬截止等待、迟到异常消费和终态通知。任务创建失败时
  关闭未移交的协程；裸进程控制流保存在固定异常组中，供观察边界恢复。调用方拥有资源和迟到任务，
  决定超时异常类型、补偿顺序及公开错误。
- `DeferredCleanupPort` 只报告未调度的关闭、未完成的任务和可报告的延迟失败。读取不创建任务或执行 I/O；
  上层通过资源所有者的 `aclose` 推进清理，任务与资源由该所有者持有。
- [工作台操作](workbench_operations.py)定义同源会话的操作标识和所需权限。新增操作不会改变账号的默认授权。
- `observability/http.py` 保存 `lyfk` 最终机器事件 Schema，以及后端、Caddy 和控制面共用的事件闭集、
  安全字段投影、完整生命周期字段关系与直接边缘响应关系；stdout 原始候选不声明最终 Schema。该模块
  不读取请求、输出日志或承担审计持久化。
- `runtime/tool_catalog.py` 定义工具规格、操作策略、执行绑定和目录查询端口；领域提供规格，应用编译
  Schema，执行核心消费注入的目录。业务插件声明各自操作策略。
- `knowledge/table.py` 与 `runtime/spreadsheet_coordinates.py` 保存规范原表编码、完整分帧、
  原格位置及坐标校验，供知识与生成边界共用；原件真实性和可读展示归知识 owner。
- `knowledge/primitives.py` 的规范 JSON 编码对精确内建字典、列表和元组直接选择容器分支，其余实现
  按 Mapping/Sequence 协议处理。每次重新检查完整内容、Unicode 标量、安全整数和 UTF-16 键序，
  不保存对象的编码或有效性结论，嵌套值变化立即影响规范字节。
  原生规范 UUIDv7 文本完整匹配小写十六进制分组、版本和 RFC 变体后直接返回；非规范原生文本和
  字符串子类通过 UUID 解析给出字段诊断，非字符串值直接拒绝，不缓存引用或有效性结论。
- `foundation/safety.py` 对原生 ASCII 文本直接匹配安全模式；非 ASCII 文本与字符串子类先执行
  NFKC、分隔符映射和零宽字符删除。每次检查当前文本，不缓存文本或检测结论。
  安全引用先拒绝首尾空白，并对 `strip()` 结果检查内部空白：原生字符串使用 Unicode 正则，
  字符串子类逐字符迭代；错误按校验顺序报告。
- 业务模块直接引用 `release_identity.py` 中的模块版本和实现引用，这些常量由发布身份同步器生成。
- 根级 `runtime_topology.py` 保存 backend、gateway、隔离网络、容器端口和静态地址，并通过显式冻结加载器
  建立进程内唯一快照，导入模块不会读取文件。当前 v5 候选策略显式登记
  Docker bridge 网关偏移，按已选子网共同派生 `.1` 网关及其来源 `/32`、`.2` backend 和 `.3`
  gateway；当前与 previous release 都只接受 v5 完整字段闭包。跨语言部署文件由校验器反向核对，
  运维与部署调用方通过显式加载器消费同一拓扑，不在前端维护代理端口投影。
- `deployment/runtime_layout.py` 以类型化角色保存运行根、宿主目录、owner、Compose source/target、运行锁与
  存储子路径；Settings、应用路径边界、Compose、宿主初始化、离线存储和 Git/Docker 排除规则从
  同一目录契约派生。
- `deployment/application_data.py` 派生受管实例的状态根、备份密钥与上传路径，并保存状态文件闭集；
  调用方仍须核验实例、文件身份及维护授权，本合同不读取或删除数据。
- `deployment/oci.py` 以锁定 manifest 摘要选择本机镜像；同一摘要的多个仓库别名按字典序稳定选择，
  不把别名数量当作镜像身份差异。调用方仍需实际检查所选引用的 RepoDigest 和 linux/amd64 平台，
  不拉取镜像或回退到可变 tag。

本包模块导入只建立纯合同；读取冻结材料的加载器由调用方显式调用。
本包不读取环境、不创建业务资源，也不保存部署开关或成员授权状态。

## 失败语义

安全引用、枚举值或冻结结构不满足契约时，在对象构造边界拒绝。本包不通过读取环境、创建默认服务
或返回空 DTO 掩盖无效输入。

## 验证入口

`uv run python -B -m pytest tests/unit/runtime/test_dependency_boundaries.py tests/unit/runtime/test_agent_contracts.py`、
`uv run lint-imports --config .importlinter`。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[deployment/](deployment)**
  - **[probes/](deployment/probes)**
    - [\_\_init\_\_.py](deployment/probes/__init__.py) — 保存部署候选一次性自检等探针输出的严格无凭据合同。
    - [self\_check.py](deployment/probes/self_check.py) — 定义部署候选业务自检收据与临时存储容量。
  - **[storage/](deployment/storage)**
    - [\_\_init\_\_.py](deployment/storage/__init__.py) — 承载部署存储代际和数据库 Schema 的纯合同，不执行文件或数据库操作。
    - [backup.py](deployment/storage/backup.py) — PostgreSQL全量备份控制面公共文档：闭合字段、调用绑定与保留分区验证。
    - [descriptions.py](deployment/storage/descriptions.py) — 存储对象说明治理的纯数据合同；不发现存储、不建立连接，也不解释业务结构。
    - [generation.py](deployment/storage/generation.py) — PostgreSQL 候选代次的状态合同，绑定数据库身份、各域结构与发布证据。
    - [schema.py](deployment/storage/schema.py) — 发布清单中认证、会话 Schema 版本与运行 Secret 的中立部署契约。
  - [\_\_init\_\_.py](deployment/__init__.py) — 集中保存部署配置、制品、发布、目录与存储治理共享的类型化契约。
  - [application\_data.py](deployment/application_data.py) — 应用实例的受管文件目录与备份密钥路径。
  - [clamav.py](deployment/clamav.py) — 安装器和导入代理共用的 ClamAV 特征库、阶段配置和实例内路径。
  - [configuration.py](deployment/configuration.py) — 登记部署 Profile 输入、Secret、TLS 与公开边缘身份的不可变契约。
  - [container.py](deployment/container.py) — 登记镜像构建、Compose 运行、容器文件系统与运维入口的不可变契约。
  - [container\_application.py](deployment/container_application.py) — 正式容器应用的维护绑定；部署器登记实例事实，知识生命周期只消费冻结身份。
  - [docker\_engine.py](deployment/docker_engine.py) — OCI 节点登记的本地 Docker 引擎。解析声明不依赖宿主平台。
  - [evaluation\_postgres.py](deployment/evaluation_postgres.py) — 评测宿主的最小数据库用途核验；完整凭据解析和服务端身份校验仍由应用驱动拥有。
  - [instance.py](deployment/instance.py) — 由规范部署根派生稳定实例身份；名称、业务配置和 release 不参与身份计算。
  - [instance\_spec.py](deployment/instance_spec.py) — 实例配置的稳定身份、宿主归属和只读资产引用。实例声明不保存容器 ID。
  - [knowledge\_instance.py](deployment/knowledge_instance.py) — 登记知识实例的物理资源，并将逻辑角色映射为该实例的网络、单元与宿主路径。
  - [knowledge\_network.py](deployment/knowledge_network.py) — 定义安装级知识网络计划；物理网段是实例输入，角色地址按固定偏移生成。
  - [knowledge\_query.py](deployment/knowledge_query.py) — 正式发布冻结知识查询绑定的纯投影；不读取安装、不创建资源、不包含凭据原文。
  - [layout.py](deployment/layout.py) — 从一个受控根派生部署控制面全部持久路径。
  - [managed\_sudo.py](deployment/managed_sudo.py) — 受管角色的固定 sudo 入口和完整授权投影；业务参数由各 helper 自行裁决。
  - [model\_services.py](deployment/model_services.py) — 模型目录编译。服务与物理容量可复用，网络授权和凭据始终属于调用用途。
  - [native\_application.py](deployment/native_application.py) — 原生应用维护的安装声明；路径、账户和服务只由受信安装器登记。
  - [node\_identity.py](deployment/node_identity.py) — 按实例登记的凭据识别宿主。SSH 公钥指纹使用 OpenSSH 的 SHA256 格式。
  - [oci.py](deployment/oci.py) — 共享 OCI layout 与本机 Docker 镜像身份的纯只读验证器。
  - [oci\_artifact\_files.py](deployment/oci_artifact_files.py) — 只读核验已转运 OCI layout 的唯一 linux/amd64 镜像闭包。
  - [package.py](deployment/package.py) — 标准安装包的固定身份与文件清单；描述不含现场路径、凭据或自身归档摘要。
  - [postgres\_catalog.py](deployment/postgres_catalog.py) — 应用库和知识库共用的 PostgreSQL 18 非受管对象判定，只声明目录查询，不建立连接。
  - [postgres\_maintenance.py](deployment/postgres_maintenance.py) — 生产 PG 宿主维护配置的纯合同；发布器和固定代理共同校验，不读取秘密。
  - [postgres\_roles.py](deployment/postgres_roles.py) — 应用 PostgreSQL 部署类型与职责闭集；规划、安装和绑定读取共用同一领域身份。
  - [protected\_instances.py](deployment/protected_instances.py) — 定义安装前的同机实例保护清单及纯资源冲突判断，不读取宿主或执行旧版本代码。
  - [python\_runtime.py](deployment/python_runtime.py) — 宿主 Python 版本要求与隔离环境。
  - [release.py](deployment/release.py) — 定义部署计划、release 输入、不可变身份及可分发产品验证摘要合同。
  - [repository\_path.py](deployment/repository_path.py) — 定义部署构建与 release 输入共享的仓库相对 POSIX 路径合同。
  - [runtime\_layout.py](deployment/runtime_layout.py) — 声明应用、部署与治理工具共用的类型化运行目录契约。
  - [runtime\_modules.py](deployment/runtime_modules.py) — 定义角色镜像静态闭包与正式 `python -m` 入口的版本化合同。
  - [supply\_chain.py](deployment/supply_chain.py) — 供应链锁定清单的类型、字段闭集与字面格式契约。
- **[foundation/](foundation)**
  - [\_\_init\_\_.py](foundation/__init__.py) — 集中保存跨边界引用、可信上下文、安全校验与异常证据等基础契约。
  - [configuration.py](foundation/configuration.py) — 把文本配置规范为顺序稳定的唯一元组，并统一投影重复项。
  - [context.py](foundation/context.py) — 服务端可信主体类型；应用上下文与知识授权共用同一枚举。
  - [document\_media.py](foundation/document_media.py) — 文档与二进制材料的输入界限，以及版面进程返回的材料和位置。
  - [enumeration.py](foundation/enumeration.py) — 把边界读取的未知值解析为调用方声明的字符串枚举，不做隐式字符串转换。
  - [exceptions.py](foundation/exceptions.py) — 运行边界共用的异步任务、异常捕获与控制流保留原语。
  - [image.py](foundation/image.py) — 读取 PNG/JPEG 头部尺寸，按调用方给定的像素上限校验。
  - [numeric.py](foundation/numeric.py) — 跨来源共用的精确十进制词法和 UTF-8 原文位置；不推断单位或业务含义。
  - [references.py](foundation/references.py) — 服务端 SafeRef、受管存储与日志关联引用的公共边界。
  - [safety.py](foundation/safety.py) — 校验未信任字段名、引用和公开合同文本。
  - [strict\_json.py](foundation/strict_json.py) — 解析及稳定编码应用与网关共有的严格 JSON；不承担文件权限、传输限额或业务根类型校验。
  - [upstream.py](foundation/upstream.py) — 定义跨 adapter 共享的安全上游失败原因闭集。
  - [versions.py](foundation/versions.py) — 应用发布版本允许 Python Beta 后缀，工具链继续要求三段精确版本。
  - [visual\_index.py](foundation/visual_index.py) — 文件库单画面的识别回执。只承载有界文本、方法和部署模型身份。
- **[knowledge/](knowledge)**
  - [\_\_init\_\_.py](knowledge/__init__.py) — 知识域跨边界合同。调用方从具体职责模块导入；本包不重导出类型。
  - [\_validation.py](knowledge/_validation.py) — 知识跨边界合同共用的严格标量和身份校验原语。
  - [analysis.py](knowledge/analysis.py) — 知识原文阅读的冻结材料目录、来源授权、范围身份与字符窗口合同。
  - [context.py](knowledge/context.py) — 知识请求范围、当前访问快照与调用截止等进程内上下文合同。
  - [dependencies.py](knowledge/dependencies.py) — 历史知识依赖身份；不保存正文、凭据或已允许结论。
  - [documents.py](knowledge/documents.py) — 文件目录选择的中立结果；选择不替代冻结授权，不保存正文。
  - [embedded\_workbook.py](knowledge/embedded_workbook.py) — Word 派生表格的原包、实际引用与原格定位；不表示独立来源或访问权限。
  - [evidence.py](knowledge/evidence.py) — 证据身份、绑定、定位、冲突事实与原文生成输入合同。
  - [maintenance.py](knowledge/maintenance.py) — 应用PostgreSQL在线删除的分阶段证据；逻辑擦除、关系重写与WAL退休分别核验。
  - [markdown\_table.py](knowledge/markdown_table.py) — 识别完整 Markdown 表格组的连续文本范围；每组自带表头，不截断单元格。
  - [numeric.py](knowledge/numeric.py) — 数值原文的有界十进制读取；不识别业务实体、单位、日期含义或换算数值。
  - [ports.py](knowledge/ports.py) — 会话、agent 知识工具与知识库共用的授权查询和原文读取边界。
  - [primitives.py](knowledge/primitives.py) — 应用与知识库共享的规范 JSON、Unicode 和 UUID 原语；只依赖标准库。
  - [purpose.py](knowledge/purpose.py) — 知识用途身份与受信产品支持范围；用途有效不表示资料已经授权。
  - [query\_request.py](knowledge/query_request.py) — 知识检索的请求、路由、资源预算与已校验执行计划合同。
  - [query\_result.py](knowledge/query_result.py) — 知识检索结果状态、证据结果与固定 envelope 合同。
  - [reauthorization.py](knowledge/reauthorization.py) — 提交恢复、历史读取与结果最终化共用的重授权合同。
  - [selection.py](knowledge/selection.py) — 精确消息空间解析的中立结果；仅返回范围或读取原因，不含目录、正文和权限结论。
  - [source\_links.py](knowledge/source_links.py) — 编码与识别链接元数据的 canonical\_node 来源路径，供正文定位和数值提取共用。
  - [sources.py](knowledge/sources.py) — 活动版本和可见来源的目录快照；目录事实不授予后续正文读取权限。
  - [table.py](knowledge/table.py) — 规范表格的完整行组编码；原表仍是一份材料，分组不拆单元格或增加表计数。
  - [table\_reading.py](knowledge/table_reading.py) — 把核验过的电子表格行投影为可读单元格，保留原坐标和公式显示值。
  - [tooling.py](knowledge/tooling.py) — 定义知识工具的调用上下文和只读接口，隔离会话与任务的存储细节。
- **[observability/](observability)**
  - [\_\_init\_\_.py](observability/__init__.py) — 集中保存审计字段与 HTTP 机器事件的标准库协议闭集。
  - [audit.py](observability/audit.py) — 认证与业务存储共用的纯标准库审计值闭集。
  - [diagnostics.py](observability/diagnostics.py) — 定义运行时唯一诊断事件、凭据脱敏和异常证据合同。
  - [execution\_context.py](observability/execution_context.py) — 应用边界绑定执行定位，模型与 HTTP 边界沿用；不影响执行核心、授权或调用结果。
  - [failure\_location.py](observability/failure_location.py) — 校验工作器失败回执并传递有界异常位置，滤除异常正文、局部变量、绝对路径和业务载荷。
  - [http.py](observability/http.py) — 定义后端、网关与运维工具共享的 HTTP 日志协议闭集。
  - [http\_envelope.py](observability/http_envelope.py) — 诊断日志记录的完整结构与 HTTP 机器字段核验。
  - [journal\_cursor.py](observability/journal_cursor.py) — 工作台 journal 的位置与查询范围编码，宿主读取器和 CLI 共享。
  - [knowledge\_read.py](observability/knowledge_read.py) — 单次知识读取的数量与阶段耗时；只观测资源操作，不保存正文、凭据或授权结论。
  - [ocr.py](observability/ocr.py) — OCR 尝试的安全阶段记录，供工作台日志与运维投影共同使用。
  - [phases.py](observability/phases.py) — 受控任务的安全阶段计时；只记录固定阶段和引用，普通输出异常不影响业务执行。
  - [retained\_streams.py](observability/retained_streams.py) — 保留日志的摘要与计数，以及容器观察的 JSON 和分帧读取。
  - [runtime\_logs.py](observability/runtime_logs.py) — 工作台与宿主管理共用的运行诊断合同；投影登记元数据及固定 Uvicorn 生命周期行，不传递日志原文。
  - [service\_logs.py](observability/service_logs.py) — 外部服务完整安全日志语义；路径与上游身份由安装适配器提供。
  - [systemd.py](observability/systemd.py) — 解析固定 C locale、UTC 的 systemd 属性；缺失事实不补成正常状态。
  - [task\_authorization.py](observability/task_authorization.py) — 授权诊断的闭集元数据供产生端、完整日志清单与运行投影共同核验。
  - [trace\_context.py](observability/trace_context.py) — 在本地安全引用与 W3C 版本 00 追踪标识之间保持稳定关联。
  - [workbench.py](observability/workbench.py) — 工作台诊断写入端与完整日志核验共用的失败事件合同。
- **[plugins/](plugins)**
  - [management.py](plugins/management.py) — 插件管理机器输出及命令动作的无资源合同，宿主 CLI 不导入应用运行时。
  - [models.py](plugins/models.py) — 插件的中立身份、配置、执行与目录合同；不持有宿主任务、存储或网络实现。
  - [ocr.py](plugins/ocr.py) — 单图 OCR 的中立结果合同；数值始终保留原文，不承载任务或账号状态。
  - [ocr\_capabilities.py](plugins/ocr_capabilities.py) — 图像识别能力和传输协议的受信登记，运行时不得用模型名称推测能力。
  - [paths.py](plugins/paths.py) — 应用运行根、已挂载状态卷和插件本地控制目录的唯一纯路径投影。
  - [runtime\_catalog.py](plugins/runtime_catalog.py) — 实例实际插件目录的非秘密证明；部署宿主和一次性诊断读取同一冻结合同。
  - [source\_result.py](plugins/source_result.py) — 带来源的插件结果合同；正文只保存在 data，来源描述只保存路径和字符范围。
  - [web.py](plugins/web.py) — 网页检索的冻结输入、单词结算和来源边界。所有校验均为纯操作，不能授予联网权。
- **[runtime/](runtime)**
  - [\_\_init\_\_.py](runtime/__init__.py) — 集中保存模型、知识库、工具与 Recognition 运行边界共享的中立契约。
  - [credentials.py](runtime/credentials.py) — 定义 AI access token 形态、中立敏感凭证值及认证请求头名称边界。
  - [exact\_identifiers.py](runtime/exact_identifiers.py) — 资料查询、入库和评测共用的显式文档编号语法。
  - [execution\_budget.py](runtime/execution_budget.py) — 在一次执行内共享绝对截止，外呼使用原剩余额度，不改变模型输入或配置身份。
  - [execution\_dispatch.py](runtime/execution_dispatch.py) — 外呼前耐久登记的中立合同；执行者绑定登记能力，调用 owner 保留原调用身份。
  - [frozen.py](runtime/frozen.py) — 跨实现 compiled profile 使用的深度不可变值对象校验。
  - [materials.py](runtime/materials.py) — 定义真实集成材料域、all-of 需求合并、准入状态与阻断错误，使应用和基础设施共享无 I/O 判定。
  - [model.py](runtime/model.py) — 定义模型提供方请求、响应与失败的中立 DTO，校验完整原生输入与请求身份。
  - [model\_configuration.py](runtime/model_configuration.py) — 模型管理请求的大小限制、回执格式与任务生成参数。
  - [model\_output.py](runtime/model_output.py) — 单次模型调用的正文接收与无内容观测。私有推理和工具参数不进入公共接收端。
  - [native\_model.py](runtime/native_model.py) — 原生多轮消息、工具及结果。具体模型协议和续接字段由适配器解释。
  - [network.py](runtime/network.py) — 网络配置诊断的无资源合同；只传递公开参数，不代表可达性或进程内存状态。
  - [options.py](runtime/options.py) — 可替换运行实现使用的非敏感扩展参数值对象。
  - [readiness.py](runtime/readiness.py) — 定义 readiness 运维安全投影及可选外部目标的 provider/adapter 中立网络契约。
  - [schema\_fields.py](runtime/schema_fields.py) — 从冻结的 JSON Schema 提取无条件成立的字段约束，供协议表达和参数诊断共用。
  - [spreadsheet\_coordinates.py](runtime/spreadsheet_coordinates.py) — XLSX 行列坐标的纯领域合同；规范表格与原件核验不得维护平行地址算法。
  - [timezone.py](runtime/timezone.py) — 项目绝对时间与人工时间的固定时区边界。
  - [tool\_catalog.py](runtime/tool_catalog.py) — 工具与操作的不可变定义；模型、授权、执行绑定及管理输出共用同一身份。
  - [tool\_documents.py](runtime/tool_documents.py) — 规范工具目录的无框架编码与语义比较；宿主管理入口不必安装业务依赖。
  - [tool\_management.py](runtime/tool_management.py) — 工具维护输出身份及实例快照位置；不读取运行环境或参与业务授权。
- **[tasks/](tasks)**
  - [\_\_init\_\_.py](tasks/__init__.py) — 任务模型和能力协作的中立合同；不包含权限实现或模型供应商协议。
  - [models.py](tasks/models.py) — 业务工具、答案事实与来源观察的标准库合同；不定义模型动作或提供方协议。
  - [outputs.py](tasks/outputs.py) — 任务轮次交付的消息、文档及其原始输出地址。
  - [sources.py](tasks/sources.py) — 任务来源绑定的闭集合同；只保存规范身份，不包含资料正文或凭据。
- [\_\_init\_\_.py](__init__.py) — 保留无 I/O 契约的显式模块导入边界，不在包根重导出 DTO、读取环境或创建运行资源。
- [edge\_public\_identity.py](edge_public_identity.py) — 定义正式 TLS 公共 IPv4 身份的版本化标准库合同。
- [errors.py](errors.py) — 工作台错误响应、会话执行与审计使用的错误码。
- [release\_identity.py](release_identity.py) — 根据发布身份生成的 Python 常量，供运行时读取和发布一致性检查使用。
- [runtime\_configuration\_deployment.json](runtime_configuration_deployment.json) — 由登记生成器维护的运行合同，供部署预检和发布摘要校验使用。
- [runtime\_topology.json](runtime_topology.json) — 声明正式服务角色、端口、容器网络和候选地址分配，供 Compose 预检与运行探针共同消费。
- [runtime\_topology.py](runtime_topology.py) — 加载单个 FastAPI 工作台服务和一个 Caddy 网关的运行拓扑。
- [tls\_edge\_probe.py](tls_edge_probe.py) — 定义无凭据 TLS 边缘探针的接口身份与闭合回执合同。
- [tls\_material\_status.py](tls_material_status.py) — 定义叶证书材料状态投影的标准库 Schema 身份。
- [workbench\_operations.py](workbench_operations.py) — 工作台同源接口的基础操作范围和会话审计标识。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
