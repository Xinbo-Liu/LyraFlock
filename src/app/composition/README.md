# Composition 运行时装配

这里把应用接口与具体实现连接起来。宿主根据校验通过的 Settings 创建 `ApplicationRuntimePlan`。
工作台根据这份运行计划准备资源，为同源接口提供
聊天、任务、知识库管理、评测和诊断所需的操作。运行容器只使用该计划、资料策略、
模型工具目录和授权目录，负责组装会话 Store、模型、插件管理器、就绪检查、日志、维护任务和受限 I/O 执行器。
这些资源由应用的 lifespan 统一管理。本模块不定义 HTTP 协议或业务规则，也不会重新读取环境变量。

## 阅读路径

| 问题                                 | 本文入口与实现来源                                                                                              |
|--------------------------------------|-----------------------------------------------------------------------------------------------------------------|
| 配置何时固定，运行资源何时创建       | [正式入口与资源所有权](#正式入口与资源所有权)；[settings_plan.py](settings_plan.py)与[runtime.py](runtime.py)。 |
| 修改模型、工具、评测或维护的组合位置 | [文件分工](#文件分工)；各叶模块负责自身装配，不从入口重新读取配置。                                             |
| 启动失败后是否开放请求，如何释放资源 | [启动失败与职责分工](#启动失败与职责分工)与[验证入口](#修改影响与验证)。                                        |

配置字段本身由[Settings](../settings/README.md)维护，跨模块启动顺序由[系统架构](../../../docs/governance/system_architecture.md#正式启动与资源所有权)说明。

## 正式入口与资源所有权

- [`services.py`](services.py) 装配会话、存储、请求治理与知识工具；`tool_catalog.py` 汇集模型工具规格，
  派生本地授权目录和实例装配视图。
  调用方直接从负责模块导入，包初始化不加载 Web、会话服务或模型客户端。
- `plan.py` 定义不可变的运行计划。`settings_plan.py` 从 Settings 中提取所需字段。
- [工作台组合入口](../../lyraflock_server/combined_application.py)将资源与 `app.main.build_runtime_lifespan` 绑定，
  按顺序启动运行容器、知识端口和工作台应用。
- `runtime.py` 在构造期只创建延迟端口；`astart()` 才在总预算内创建线程池、加载上游 profile、
  校验会话 PostgreSQL、装配工具与模型、执行首轮维护并绑定请求代理。运行容器在绑定实例策略存储后
  启动插件，拥有其完整启停生命周期；认证 PostgreSQL 由 auth bundle 独立管理。
- HTTP 路由从应用创建时就持有稳定代理，资源初始化、启动检查及本次工具快照发布全部完成后才绑定委托。
  启动期间关闭会先取消主装配，待其停止向容器登记资源后与启动回滚共用一个关闭序列。未随取消结束的知识装配
  仍由同一生命周期所有者持有，真实结束后补偿关闭。关闭或启动失败时先解绑代理，再按逆序和
  单资源预算尝试关闭已创建对象。等待超时后继续持有真实关闭任务，
  其余资源各自获得关闭机会；runner 最后尝试关闭，不以此保证先前资源已经释放。

容器的首次关闭序列由共享任务执行；取消某个观察者不会启动第二个关闭序列。序列结束后的显式关闭
共用延迟观察，重试未调度工作并读取嵌套所有者的结果。已收集但未交付的失败不会因观察者取消而丢失；
首次关闭序列的失败在后续调用中继续报告，迟到清理成功不改写该结论。

## 文件分工

- `paths.py` 以纯词法方式把 Settings 中的本地路径固定到启动器提供的绝对应用根，拒绝逃逸和依赖
  CWD 的路径解释；具体文件或目录的类型、链接和权限由取得资源的基础设施边界检查。
- [工作台会话](../../business_workbench/context.py)核对账号、角色、组织和分区。授权目录依据受管的工具配置生成。
- `upstream.py` 在 lifespan 按运行计划读取模型凭据，编译提供方并装配 readiness 探针。
  存储首装复用同一登记规则，只取模型引用和管理能力。[模型登记实现](../infrastructure/model_registration.py)
- `evaluation_model.py` 按评测受理时的快照，从部署登记中选出原模型及其凭据，核对配置身份后装配该网关。
  原执行身份失效或退出时关闭资源。
- `knowledge_evaluation_runtime.py` 核验安装身份，装配存储、查询和模型资源，并通过本机控制通道逐次
  取得宿主绑定的当前操作者与场景权限。逐轴编排、结果投影和校准循环由 [app.evaluation](../evaluation)
  拥有，观察与执行完成状态经原控制通道提交。校准仅装配检索和材料重授权；独立会话数据库与生成模型资源
  仅由版本业务评测打开。
- `plugins.py` 显式登记受信专项与 MCP Provider，绑定实例配置、凭证解析、材料门禁、操作回执和私有控制端点。
  通用插件管理器拥有在线启停及刷新；任务层只持有轮次合同和通用调用端口。
  模型工具目录及派发规则见[工具定义与管理](../../../docs/tools/README.md)。
- `services.py` 组合会话服务、正式 Store、请求治理、存储维护、模型运行时与插件任务绑定。
- `knowledge_maintenance.py` 为删除工作器装配应用日志与清理证明核验。宿主适配器解析原安装、存储和进程上下文；工作器不持数据库凭据，也不加载会话与模型运行时。

## 启动失败与职责分工

- 应用配置、路径、Schema、材料策略或共享资源装配与首轮维护失败时中止启动，不绑定请求代理。
  插件配置文件或控制服务不可用也中止启动；单插件在配置校验、连接或启动时发生的普通错误由
  插件管理器保存，不阻止核心对话启动。已启用模型的必需材料未准入时装配受阻断的模型网关，
readiness 报告 `not_ready`。可选插件异常时，插件检查报告 `degraded`。状态含义与能力限制见
  [就绪状态规则](../../../docs/governance/readiness_and_errors.md)。
- 本目录的 factory、模块导入和正式 OpenAPI 投影不创建运行目录、打开 PostgreSQL 或访问网络。
  工作台显式 Schema 导出由[独立导出器](../../../scripts/contracts/sync_business_workbench_openapi.py)创建临时静态页面壳，
  并绑定未启动的账户端口，不打开数据库或启动本目录装配的资源。
- 正式装配要求真实 Store、认证和受管执行资源。内存 Store、空认证及全局线程池均禁止作为回退。测试替身由测试入口显式注入。
- HTTP 层核对站点、工作台会话及写请求证明，应用服务维护任务状态，各适配器处理服务端协议。

## 修改影响与验证

修改装配顺序或资源所有权可能造成请求提前开放、资源泄漏、超时竞态或正式/合同应用混用。按受影响边界选择验证：

```powershell
uv run python -B -m pytest -q tests/unit/composition
uv run python -B -m pytest -q tests/unit/business_workbench tests/integration/business_workbench
uv run python -B -m pytest -q tests/unit/runtime/test_dependency_boundaries.py
uv run lint-imports --config .importlinter
uv run mypy src/app/composition src/app/main.py
```

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[workbench/](workbench)**
  - [\_\_init\_\_.py](workbench/__init__.py) — 工作台编译器与运行入口共同使用的安装和配置合同。
  - [application\_resources.py](workbench/application_resources.py) — 工作台实例的唯一宿主资源清单；所有可变名称和路径均由同一实例绑定派生。
  - [installation.py](workbench/installation.py) — 读取工作台安装配置，将网络入口、独立数据根和运行依赖分别校验。
  - [oci\_configuration.py](workbench/oci_configuration.py) — 读取 OCI Web 角色的固定挂载与实例配置，构造业务装配所需的运行视图。
  - [retained\_logs.py](workbench/retained_logs.py) — 按工作台事件合同核验完整后端日志，供两种工作台安装共用。
  - [runtime\_binding.py](workbench/runtime_binding.py) — 工作台 Web 进程可见的实例身份、网络端点和运行角色凭据。
- [\_\_init\_\_.py](__init__.py) — 应用装配包；调用方从负责模块导入，独立任务不加载会话与模型装配。
- [agent\_configuration.py](agent_configuration.py) — 把已校验 Settings 的中立 agent 资源配置投影给任务装配，不携带认证或模型细节。
- [attachment\_reader.py](attachment_reader.py) — 把会话资料读取连接到宿主已装配的 OCR 与视觉模型。每次调用共用任务剩余期限和模型容量。
- [evaluation\_model.py](evaluation_model.py) — 评测复用产品的任务模型、展示时区和合成日历快照，保留实际配置与执行身份。
- [knowledge.py](knowledge.py) — 在应用 lifespan 中装配知识检索、授权目录与原文读取，并连接当前认证、双时钟和锁定时区数据。
- [knowledge\_evaluation\_runtime.py](knowledge_evaluation_runtime.py) — 固定一次性入口装配实际查询、模型与本机控制通道；不注册工作台或正式应用 HTTP 路由。
- [knowledge\_maintenance.py](knowledge_maintenance.py) — 为固定删除入口装配应用证据核验，沿原义务比对宿主观察和分阶段清理结果。
- [knowledge\_tools.py](knowledge_tools.py) — 组合根连接知识域工具实现与应用执行身份适配器。
- [mcp\_instances.py](mcp_instances.py) — 将在线实例操作连接到宿主准入文件、同一运行管理器和持久操作回执。
- [model\_admission.py](model_admission.py) — 把受管目录与实际模型资源引用绑定为共享许可，不由业务或模型适配器创建锁文件。
- [model\_configuration.py](model_configuration.py) — 将实例模型登记、Agent 运行配置与开发日历编译为评测任务的安装文件。
- [model\_profiles.py](model_profiles.py) — 把应用配置快照与模型网关衔接；实例策略不进入模型实现或 Agent 核心。
- [network.py](network.py) — 把各配置所有者的纯解析结果汇总为网络事实；不装配应用或创建网络资源。
- [paths.py](paths.py) — 从 Settings 语义元数据发现全部本地路径，在应用装配与实例管理入口按显式根冻结为绝对路径。
- [plan.py](plan.py) — 定义工作台实例的应用运行计划。
- [plugins.py](plugins.py) — 登记受信专项实现和 MCP 接入，连接插件资源、任务桥接及实例本地运维。
- [runtime.py](runtime.py) — 在 FastAPI lifespan 内懒装配会话存储、请求治理、模型、业务插件、readiness 与维护任务，全部启动成功后绑定延迟应用端口，并在失败或关闭时逆序释放已创建资源。
- [services.py](services.py) — 装配本地会话与任务存储、请求治理、知识读取和模型端口，并接收插件任务绑定。
- [settings\_plan.py](settings_plan.py) — 从已校验的实例设置构造存储、会话和模型计划。
- [tool\_catalog.py](tool_catalog.py) — 汇集领域工具定义，生成实例装配视图与宿主业务权限支持目录。
- [upstream.py](upstream.py) — 从运行计划加载上游凭据和提供方，并按材料状态组装独立 readiness 探针。
- [visual\_recognition.py](visual_recognition.py) — 实例级单图识别，共用现有部署、策略修订和模型容量。
- [web.py](web.py) — 把真实激活状态与部署/持久修订相交，拒绝尚未完成切换的进程。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
