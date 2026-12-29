# src 正式 Python 源码

这里存放正式发行的 Python 包源码。修改网页请先看[第一次修改工作台](../docs/development/first_change.md)。要了解后端如何处理请求，可以从[一次消息的执行过程](../docs/architecture/execution_flow.md)开始，再按下表查找相应代码。

跟踪一项智能体任务时，依次查看[同源接口](business_workbench/README.md)、[应用服务](app/README.md)和[执行核心](agent_runtime/README.md)。要改智能体管理功能，请从[目录路由](business_workbench/agents.py)查起。要改分工和步骤依赖，请先看[协作服务](app/application/collaboration/service.py)。如果任务还调用了模型或知识库，再查看相应的适配器。

[项目配置](../pyproject.toml)的 `tool.lyraflock.repository-layout` 声明包路径、生命周期和交付方式。wheel 收录登记为 `production/wheel` 的包、包内 README 和只读资源，元数据使用 [PACKAGE.md](../PACKAGE.md)。部署脚本、前端、测试和完整文档随源码提供。

## 按变更定位

| 变更对象                      | 先读的实现说明                                                                                      | 跨模块规则                                                                                                                                                   |
|-------------------------------|-----------------------------------------------------------------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------|
| HTTP 入口、配置加载与资源装配 | [app](app/README.md)、[Settings](app/settings/README.md)、[Composition](app/composition/README.md)  | [系统架构](../docs/governance/system_architecture.md)。                                                                                                      |
| 会话、任务受理与恢复          | [Conversation](app/application/conversation/README.md)、[Agent 执行核心](agent_runtime/README.md)   | [消息执行恢复](../docs/governance/message_execution_recovery.md)。                                                                                           |
| 模型提供方与聊天参数          | [模型网关](model_gateway/README.md)、[模型配置服务](app/application/model_configuration/service.py) | [模型配置与任务快照](../docs/governance/model_configuration.md)。                                                                                            |
| 内部工具、时间策略与图片 OCR  | [内部插件](internal_plugins/README.md)、[插件配置用例](app/application/plugins/configuration.py)    | [插件架构](../docs/plugins/README.md)、[OCR](../docs/plugins/ocr/README.md)、[时间上下文](../docs/governance/message_execution_recovery.md#时间校准上下文)。 |
| 内部插件与外部工具            | [图片识别](internal_plugins/README.md)                                                              | [插件合同](../docs/plugins/README.md)                                                                                                                        |
| 知识导入、构建、查询或授权    | [知识库实现](knowledge_base/README.md)                                                              | [当前知识库合同](../docs/knowledge_base/contract/README.md)。                                                                                                |
| PostgreSQL、备份或数据清理    | [通用存储治理](app/infrastructure/storage/README.md)                                                | [数据生命周期](../docs/governance/data_lifecycle.md)。                                                                                                       |

模块 README 解释职责与操作，专题文档维护跨模块协议；下方生成树用于查找物理文件。
工作台的同源请求、响应和事件见[工作台 OpenAPI](business_workbench/openapi.json)。

## 职责边界

[app](app/README.md) 拥有 FastAPI 入口、业务用例、持久化适配和组合根；会话向
[agent_runtime](agent_runtime/README.md) 提交任务，由其推进模型轮次、工具批次、独立子任务及恢复。
[model_gateway](model_gateway/README.md) 负责模型提供方装配、协议适配、材料准入和调用治理；
应用负责采用回答前的来源、计算与输出安全校验。

[internal_plugins](internal_plugins/README.md) 持有独立 OCR 引擎协议。应用插件服务管理资源、实例策略和调用权限。目录中的时间、计算和知识能力
复用各自已有入口，目录分类不新增资源包装，也不决定某项能力能否被模型调用。

[knowledge_base](knowledge_base/README.md) 拥有资料导入、索引构建、发布和授权读取，通过组合根提供知识工具。
跨领域稳定值对象与窄合同归 [agent_contracts](agent_contracts/README.md)。

[runtime_control](runtime_control/README.md) 提供通用宿主、容器和资源控制；
[host_filesystem](host_filesystem/README.md) 提供稳定文件身份、受控路径与精确操作；
[safe_upstream](safe_upstream/README.md) 提供业务 HTTP、运维 API/SSE 和 TCP/TLS readiness 的安全出站原语。
调用方拥有各自的业务策略、受信目录、权限和成功条件。具体文件由下方生成的职责树导航。

应用通过包资源接口加载 wheel 中的只读资源。组合入口显式传入运行数据根。运行包与前端源码分开构建，定位资源时禁止从当前工作目录或安装位置的父目录推断仓库根。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[agent\_contracts/](agent_contracts/README.md)** — agent\_contracts 中立契约层
- **[agent\_runtime/](agent_runtime/README.md)** — Agent 执行核心
- **[app/](app/README.md)** — 应用核心
- **[business\_workbench/](business_workbench/README.md)** — 工作台服务与界面
- **[host\_filesystem/](host_filesystem/README.md)** — 宿主文件系统机制
- **[internal\_plugins/](internal_plugins/README.md)** — 内部插件
- **[knowledge\_base/](knowledge_base/README.md)** — knowledge\_base 知识库实现
- **[lyraflock\_server/](lyraflock_server/README.md)** — 工作台服务入口
- **[model\_gateway/](model_gateway/README.md)** — model\_gateway 模型网关
- **[runtime\_control/](runtime_control/README.md)** — 宿主运行控制
- **[safe\_upstream/](safe_upstream/README.md)** — safe\_upstream 安全出站边界

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
