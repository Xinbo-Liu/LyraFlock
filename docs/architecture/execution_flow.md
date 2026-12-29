# 从选择智能体到任务交付

用户发送消息后，系统先找到对应的会话，确定可用的智能体版本，再接收请求并创建任务。执行期间，智能体可以调用模型和工具，向用户追问，或返回结果。客户端重新连接后，可以从任务记录中找回进度。

**普通任务**　[同步受理与异步执行](#同步受理与异步执行)介绍服务端怎样接收消息并在后台执行任务。用户回答追问时，系统必须把回复交给原任务中正在等待回答的那一轮。

**多智能体协作**　[协作调度器](../module_design/collaboration.md)先检查每一步由谁执行、使用哪个版本，以及前置条件是否满足。只有符合启动条件的步骤才会进入任务执行流程。

**根据资料回答**　下文以上传表格为例，说明智能体怎样请求读取权限、调用工具并找到原文。纯文本任务无需上传文件。图中展示的是实现流程，具体功能能否使用还需在目标站点验证。

<a id="一条消息从浏览器到证据"></a>

## 进程与信任边界

```mermaid
flowchart LR
    B["浏览器"] -->|HTTPS| E["站点网关"]
    subgraph Site["受管站点"]
      E --> W["工作台 HTTP<br/>与静态资源"]
      W --> A["账号、请求上下文<br/>与应用服务"]
      A --> R["任务执行<br/>与宿主插件"]
      W --> O["上传交接与 OCR"]
      A --> P[("应用 PostgreSQL")]
      O --> P
      R --> P
      O --> F["受控文件<br/>与导入端口"]
      R --> K["知识查询端口"]
    end
    F --> C["知识控制与构建进程"]
    C --> D[("知识数据库、对象<br/>和向量存储")]
    K --> D
    C --> V["嵌入服务"]
    K -->|混合检索| V
    C --> Z["资料解析"]
    R --> M["按能力绑定的推理端点"]
    R --> T["获准的 MCP 服务"]
```

图中的一个框代表一组职责。HTTP、应用用例和任务执行可以位于同一进程。知识查询与导入使用不同身份和端口。嵌入用于查询与构建，解析属于导入路径。浏览器只访问站点。凭据、存储路径、工具目标、出站连接策略由服务端持有。

- [站点分派](../../src/lyraflock_server/origin_dispatch.py)检查路径与主机，[HTTP 应用](../../src/lyraflock_server/workbench_http.py)提供登记的资源和请求入口。片段路由不会把用户的工作区状态发给网关。探针走[回环通道](../../src/lyraflock_server/health.py)。
- [组合入口](../../src/lyraflock_server/combined_application.py)接入账号和上传存储，构建插件运行时、知识管理端口、OCR、导入队列和站点生命周期。安装信息由[工作台容器入口](../../src/lyraflock_server/oci/web.py)读取。业务代码不需要持有容器引擎的控制权。
- [运行容器](../../src/app/composition/runtime.py)在 `astart` 期间创建资源并绑定延迟服务。依赖尚未绑定时，端口不可用。`aclose` 解绑并关闭所持有的资源。进程存活、依赖就绪与单个模型能否接收新工作分别判断。关闭浏览器连接不会关闭宿主资源。

## 依赖如何装配

```mermaid
flowchart TD
    Root["lyraflock_server 与 app.composition"] -->|装配| Web["business_workbench"]
    Root -->|绑定实现| Infra["app.infrastructure"]
    Root -->|注入| App["app.application"]
    Web -->|受信身份和 DTO| App
    App -->|定义协议| Ports["存储、授权、模型与工具端口"]
    Infra -.->|实现端口| Ports
    App -->|运行轮次| Runtime["agent_runtime"]
    Runtime -->|请求操作| Out["模型与工具执行端口"]
    Infra -.->|适配| Out
    Out --> Providers["model_gateway、知识适配器、宿主插件"]
```

实线表示装配或调用，虚线表示协议实现。运行时接受模型轮次、工具目录和执行端口。它无需了解登录表或知识库物理存储。跟踪具体依赖时从[服务工厂](../../src/app/composition/services.py)进入 `build_conversation_services`，再看[任务执行器](../../src/app/application/tasks/runner.py)和[工具装配](../../src/app/composition/tool_catalog.py)。修改某个提供方优先沿其适配器向外追踪，只有新增跨提供方语义才需要检查公共合同。

## 同步受理与异步执行

工作台通过 `POST /conversations/{conversation_id}/messages` 提交消息。下图省略站点前缀，并将 HTTP 路由与会话用例合在一列。执行器与响应可以并行推进，不能根据浏览器收到回执的时刻推算模型启动时间。`trace_id` 用来排障。业务重放依靠持久请求键及摘要，刷新页面产生的新跟踪号不产生新任务。

```mermaid
sequenceDiagram
    participant B as 工作台
    participant C as 消息入口与会话用例
    participant S as 任务服务
    participant D as PostgreSQL
    participant R as 执行器
    B->>C: 提交消息与请求键
    C->>C: 核对身份与发送权限
    C->>D: 核对归属，保留幂等身份与租约
    alt 已有可复用记录
        D-->>C: 原提交引用
        C->>C: 按当前权限核验投影
    else 新任务
        C->>S: 上下文、资料与随附消息
        S->>S: 核对工具与轮次授权
        S->>D: 同时提交任务、首轮与消息
        D-->>S: 受理记录
        S->>R: 调度可执行任务
        S-->>C: 任务引用
    end
    C-->>B: 可见的消息回执
    opt 任务可被领取
        R->>D: 获取执行租约
        R->>R: 模型、工具与引用核验
        R->>D: 保存步骤和结果
        B->>S: 经同源路由按任务和轮次读取
        S->>D: 再次核权并读取
        S-->>B: 公开投影或受控错误
    end
```

1. [消息路由](../../src/business_workbench/application.py)的 `send_message` 用服务器会话构造上下文并校验操作。失败时无需构造模型请求。
2. [协调器](../../src/app/application/conversation/message_execution.py)管理短请求的限流、心跳和重放。[消息用例](../../src/app/application/conversation/message_use_case.py)保留用户消息身份并处理异常清算。短请求租约与后台任务执行租约的所有者不同。
3. [会话任务流](../../src/app/application/conversation/task_flow.py)解析资料和历史。[交互分流](../../src/app/application/conversation/task_interaction.py)对新任务使用会话标识与用户消息标识形成请求键，明确补答走 `answer_input`。同键不同内容必须处理冲突。
4. [任务服务](../../src/app/application/tasks/service.py)先检查重放，再构造新轮次。绑定模型的时点取决于存储是否支持受理时绑定。[PostgresTaskStore.admit](../../src/app/infrastructure/task_store/store.py)负责持久提交。请求准入、任务提交、后台推理有各自的失败边界。
5. 执行器领取后按[恢复规则](../governance/message_execution_recovery.md)保存模型和工具状态。未完成上传交接时，任务可能已经受理但尚未开始推理。回答草稿可以撤回，客户端用最终任务结果确认交付。

## 数据在何处改变形态

```mermaid
flowchart TB
    A["会话、附件引用、知识选择"] --> B["受理快照及本轮可用资源"]
    B --> C["模型请求与工具目录"]
    C --> D["候选调用或回答"]
    D -->|工具| E["受权执行与持久回执"]
    E -->|受控观察值| C
    D -->|回答| F["原文、数值、权限与输出检查"]
    E --> F
    F -->|通过| G["公开结果、脚注和下载引用"]
    F -->|不足| H["更正、缺证说明或等待用户"]
    G -->|再次访问| I["按当下授权打开原文或下载"]
```

原件保留在受控存储，消息保存引用。模型生成的候选文字和工具调用参数不构成访问许可，也不能证明某个数据来自指定原文。实际读取的原文、版本身份和工具回执分别由各自的端口提供。即使旧回答可见，打开原件时仍需独立授权。

## 从现象反查

- **发送请求后没有收到响应**　先用原请求的标识查询处理记录，确认请求是在系统接收前失败，还是在提交后断线。不要为了试探结果而再次执行外部操作。
- **只见进度，看不到正文**　核对轮次、事件游标与读权限。正在等待材料、等待用户或撤回草稿时，页面应呈现当前状态。见[前端状态](../frontend/workbench.md)。
- **进程重启**　从持久候选、执行租约与最近步骤判断。已完成回执可重读，外部结果未知须先核实。涉及多分支时再检查[结果依赖](../module_design/collaboration.md)。
- **管理员更新了配置**　请对照[配置与执行](../governance/system_architecture.md#配置与执行的关系)，确认任务开始时保存了哪些配置。权限、当前时间和可用容量仍按执行时的情况判断。
