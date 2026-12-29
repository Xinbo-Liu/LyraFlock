<!-- GENERATED: scripts.docs.sync_operator_cli_reference; DO NOT EDIT -->
# LyraFlock Operator CLI 命令参考

命令目录提供 57 条机器命令，其中 53 条也可通过人工入口调用。
机器入口将最终结果和流事件以规范 JSON 写入 stdout。人工入口也将最终结果写入 stdout。
两种入口都将预览、提示、进度和错误诊断写入 stderr，并以退出码表示结果状态。

人工示例使用默认安装名称 `lyfk`。自定义名称的实例使用安装时指定的命令。
实例根下的工作台入口自动传入配置根或编辑目录。下文列出完整发布入口的参数，日常调用见[实例配置手册](../instance-configuration.md)。
“可直接运行”表示示例参数完整。命令仍会核对权限和实例状态，并按需显示预览、请求确认。
自动化示例中的 `RELEASE_ROOT` 和 `DEPLOY_PYTHON` 必须指向同一份已核验材料。
标准包通过包根和 `management.python` 或准备回执定位随包解释器；源码部署按运维手册
从 `.python-version` 定位受管解释器。两种方式均可从任意工作目录调用。

已安装入口绑定自身部署根。通过源码入口查询实例时，按命令提供 `--profile` 或 `--deployment-root`。
源码 `tools validate` 省略目标时仅验证软件定义。模型与插件管理、工具验证与状态查询、网络查询
也可用 `--runtime-root` 指定本机应用。该选项与部署实例参数互斥。相对路径从调用时的工作目录
计算，按词法折叠点段并保留符号链接，由实例和文件检查继续校验。
在日常运维中，Profile 用于选择实例；执行 `deploy` 时，它提供待发布的配置。

## Operator 分类

### 常用

- `lyfk model list` — 列出已登记模型：实例生成策略与任务快照分开，保存后新任务生效。
- `lyfk model show` — 查看实例模型配置：实例生成策略与任务快照分开，保存后新任务生效。
- `lyfk model update` — 保存实例模型配置：实例生成策略与任务快照分开，保存后新任务生效。
- `lyfk model history` — 读取模型配置历史：实例生成策略与任务快照分开，保存后新任务生效。
- `lyfk model restore` — 恢复历史模型参数：实例生成策略与任务快照分开，保存后新任务生效。
- `lyfk model activate` — 切换新任务默认模型：实例生成策略与任务快照分开，保存后新任务生效。
- `lyfk model prepare` — 准备新登记模型：实例生成策略与任务快照分开，保存后新任务生效。
- `lyfk plugins list` — 列出实例插件：通过已绑定实例的私有控制端点管理插件；操作回执可按原 ID 查询。
- `lyfk plugins status` — 查看插件状态：通过已绑定实例的私有控制端点管理插件；操作回执可按原 ID 查询。
- `lyfk plugins validate` — 验证插件配置：通过已绑定实例的私有控制端点管理插件；操作回执可按原 ID 查询。
- `lyfk plugins enable` — 启用插件：通过已绑定实例的私有控制端点管理插件；操作回执可按原 ID 查询。
- `lyfk plugins disable` — 停用插件：通过已绑定实例的私有控制端点管理插件；操作回执可按原 ID 查询。
- `lyfk plugins refresh` — 刷新插件资源：通过已绑定实例的私有控制端点管理插件；操作回执可按原 ID 查询。
- `lyfk plugins operation` — 查询插件管理操作：通过已绑定实例的私有控制端点管理插件；操作回执可按原 ID 查询。
- `lyfk plugins configuration` — 读取插件实例配置：人工入口显示插件身份和配置修订；机器命令 plugins-configuration 返回完整非秘密策略 JSON。
- `lyfk plugins configure` — 保存插件实例配置：按预期修订保存配置。结果未知时，先用机器命令 plugins-configuration 读取完整配置并核对当前修订，避免重复提交。
- `lyfk plugins validate-draft` — 纯校验插件配置草稿：按当前修订和部署准入校验草稿，返回摘要与时间，不保存配置、读取凭据或建立连接。
- `lyfk plugins probe` — 探测 MCP 协议与目录元数据：使用草稿连接上游，只读取协议和目录元数据并保存回执，可按原操作 ID 查询。草稿和启用状态保持原样，全程不调用业务工具。
- `lyfk tools list` — 列出工具：列出当前软件支持的模型工具；机器输出可作为 diff 输入。
- `lyfk tools describe` — 描述工具：查看工具输入、结果及操作策略。
- `lyfk tools validate` — 验证工具目录：复用生产编译和绑定检查，不启动业务资源；未选实例时只验证软件定义。
- `lyfk tools status` — 查看实例工具状态：核验实际进程的装配样本并显示快照更新时间；不探测资源健康，也不评估成员权限。
- `lyfk tools diff` — 比较工具目录：区分工具增删、契约、权限、策略和说明变化。
- `lyfk network show` — 查看网络配置：展示配置来源及轻量运行证据，不探测外部网络。
- `lyfk entry show` — 查看命令入口：核验命令名称及所属实例，不执行入口文件。
- `lyfk deploy` — 部署：完成候选、自检、发布资格与一次确认切换。
- `lyfk status` — 查看状态：默认查询完整运行态；--quick 仅检查活动登记、容器、systemd 与存储绑定，并列出未采集范围。
- `lyfk doctor` — 运行诊断：检查当前部署基础设施并返回稳定分级。
- `lyfk logs` — 查看日志：读取或跟随部署容器、宿主工作台后端的日志。部署实例参数仅适用于容器。

### 部署与恢复

- `lyfk config status` — 查询活动配置和模型目录：按服务列出各用途、容量与归属，并核对期望源及冻结运行投影。
- `lyfk config compile` — 编译实例和各节点配置：使用实例身份、模型服务目录和插件声明生成本次配置。
- `lyfk config init` — 初始化 OCI 实例配置：从本机声明生成独立管理入口，不启动容器或模型。
- `lyfk config restore-projections` — 恢复当前代模型投影：核对冻结源和在用消费者，恢复模型目录、协议回执与发布证明。
- `lyfk config publish` — 按用途发布模型端点与容量：核对本机、共享节点和活动摘要，保留在途任务并验证发布结果。
- `lyfk config add-models` — 在当前工作台追加模型服务与用途绑定：核对本机、共享节点和活动摘要，保留在途任务并验证发布结果。
- `lyfk node status` — 核对本机角色：按本机身份选择实例角色，核对共享服务与本实例容器的实际镜像和状态。
- `lyfk node apply` — 安装或更新本机角色：按本机身份选择实例角色，核对共享服务与本实例容器的实际镜像和状态。
- `lyfk node remove` — 卸载本机角色：按本机身份选择实例角色，核对共享服务与本实例容器的实际镜像和状态。
- `lyfk plugins register` — 登记新的 MCP 实例：实际变更须取得实例维护排他锁。中断后按原操作显式恢复，启动过程不会自动重放。
- `lyfk plugins resume` — 显式恢复原插件登记操作：实际变更须取得实例维护排他锁。中断后按原操作显式恢复，启动过程不会自动重放。
- `lyfk release plan` — 生成发布计划：只读计算当前候选发布计划，不授予部署权限。
- `lyfk candidate-abort` — 清理候选：按登记 journal 清理尚未进入正式发布的候选。
- `lyfk package prepare` — 准备标准包：在稳定位置保存管理材料与固定选择，返回可查询和续作的准备记录。新安装使用受信源码 lyfk 或已核验标准包 lyfk 的未绑定入口；完整布局及 env/Profile 示例见 deploy/OPERATIONS.md 的人工部署说明。
- `lyfk history` — 查看历史：按更新时间查看当前登记发布历史。

### 证据与支持

- `lyfk evidence query` — 查询证据：按 Trace 查询有界统一证据。
- `lyfk evidence summary` — 汇总证据：汇总有界时间窗的统一证据来源。
- `lyfk deployment-export` — 导出部署清单：读取当前实例的静态材料，受控保存现场清单；保存成功与部署健康分别表达。
- `lyfk support-bundle` — 生成支持包：生成容量有界、凭据脱敏且不覆盖现有文件的支持包。

### 存储

- `lyfk storage schema-status` — 查看存储结构状态：展示全部登记域的版本、结构摘要与发布声明版本；此查询不复核现场目录或授予发布资格。
- `lyfk backup list` — 列出备份：列出备份 catalog 和默认保留预览。
- `lyfk backup verify` — 验证备份：真实解密验证指定备份组。
- `lyfk backup prune` — 清理旧备份：验证最新保留制品并按 catalog 摘要清理旧备份。

### 安全材料

- `lyfk rotation status` — 查看轮换状态：查询证书与凭据材料的安全元数据状态。

## Canonical 命令全集

下列顺序就是 catalog 顺序。`VISIBLE/FIXED` 只控制 Operator 参数投影；canonical 参数
始终完整可见。`query` 与 `extended` 分别使用中央 60 秒与 1800 秒单条外部命令默认预算；状态采集等
命令的总预算进一步限制剩余执行时间，镜像构建等专用阶段使用各自预算。

### `config-status` — 查询活动配置和模型目录

按服务列出各用途、容量与归属，并核对期望源及冻结运行投影。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" config-status --instance-root <INSTANCE_ROOT>`
- Operator：`lyfk config status --instance-root <INSTANCE_ROOT>`
- 副作用：只读（`read_only`）
- 执行：Linux root；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockConfigurationCheck/v1`；退出政策 `document_exit_code`
- 参数：

  - `--instance-root`：实例活动配置根；必填；路径。

- 调用示例：

  - 替换现场值后运行：`lyfk config status --instance-root <INSTANCE>`
    - 值来源：选择业务节点上的实例配置根。

### `config-compile` — 编译实例和各节点配置

使用实例身份、模型服务目录和插件声明生成本次配置。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" config-compile --desired <DESIRED> --output <OUTPUT>`
- Operator：`lyfk config compile --desired <DESIRED> --output <OUTPUT>`
- 副作用：准备安装材料（`preparation`）
- 执行：普通权限；`extended` 单条外部命令默认预算 1800 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockConfigurationCheck/v1`；退出政策 `document_exit_code`
- 参数：

  - `--desired`：实例的三份期望配置所在目录；必填；路径。
  - `--output`：存放生成物的新目录；必填；路径。

- 调用示例：

  - 替换现场值后运行：`lyfk config compile --desired <DESIRED> --output <GENERATION>`
    - 值来源：输出到独立目录。

### `config-init` — 初始化 OCI 实例配置

从本机声明生成独立管理入口，不启动容器或模型。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" config-init --desired <DESIRED> --instance-root <INSTANCE_ROOT> --expected <EXPECTED> --deployment-lock <DEPLOYMENT_LOCK>`
- Operator：`lyfk config init --desired <DESIRED> --instance-root <INSTANCE_ROOT> --expected <EXPECTED> --deployment-lock <DEPLOYMENT_LOCK>`
- 副作用：生产状态变更（`production`）
- 执行：Linux root；`extended` 单条外部命令默认预算 1800 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockConfigurationCheck/v1`；退出政策 `document_exit_code`
- 参数：

  - `--desired`：实例的三份期望配置所在目录；必填；路径。
  - `--instance-root`：尚未创建的实例管理目录；必填；路径。
  - `--expected`：编译得到的完整配置摘要；必填；字符串。
  - `--deployment-lock`：本实例的部署锁文件；必填；路径。

- 调用示例：

  - 替换现场值后运行：`lyfk config init --desired <DESIRED> --instance-root <INSTANCE> --expected <EXPECTED> --deployment-lock <LOCK>`
    - 值来源：在新实例上执行一次，服务启动后再核验模型。

### `config-restore-projections` — 恢复当前代模型投影

核对冻结源和在用消费者，恢复模型目录、协议回执与发布证明。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" config-restore-projections --instance-root <INSTANCE_ROOT> --expected <EXPECTED>`
- Operator：`lyfk config restore-projections --instance-root <INSTANCE_ROOT> --expected <EXPECTED>`
- 副作用：生产状态变更（`production`）
- 执行：Linux root；`extended` 单条外部命令默认预算 1800 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockConfigurationCheck/v1`；退出政策 `document_exit_code`
- 参数：

  - `--instance-root`：实例配置根；必填；路径。
  - `--expected`：当前活动配置的完整摘要；必填；字符串。

- 调用示例：

  - 替换现场值后运行：`lyfk config restore-projections --instance-root <INSTANCE> --expected <EXPECTED>`
    - 值来源：仅恢复只读展示文件；其他部署漂移必须先按原发布操作处理。

### `config-publish` — 按用途发布模型端点与容量

核对本机、共享节点和活动摘要，保留在途任务并验证发布结果。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" config-publish --instance-root <INSTANCE_ROOT> --receipts <RECEIPTS> --expected <EXPECTED> --operation <OPERATION> [--window <WINDOW>]`
- Operator：`lyfk config publish --instance-root <INSTANCE_ROOT> --receipts <RECEIPTS> --expected <EXPECTED> --operation <OPERATION> [--window <WINDOW>]`
- 副作用：生产状态变更（`production`）
- 执行：Linux root；`extended` 单条外部命令默认预算 1800 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockConfigurationCheck/v1`；退出政策 `document_exit_code`
- 参数：

  - `--instance-root`：实例配置根；必填；路径。
  - `--receipts`：候选代的推理节点回执目录；必填；路径。
  - `--expected`：当前活动配置的完整摘要；必填；字符串。
  - `--operation`：本次发布的唯一操作号；必填；字符串。
  - `--window`：排空、切换与验证窗口秒数，范围为 1 到 600；可选；整数；默认 `60`。

- 调用示例：

  - 替换现场值后运行：`lyfk config publish --instance-root <INSTANCE> --receipts <RECEIPTS> --expected <EXPECTED> --operation <OPERATION>`
    - 值来源：操作号复用于本次中断重试。

### `config-add-models` — 在当前工作台追加模型服务与用途绑定

核对本机、共享节点和活动摘要，保留在途任务并验证发布结果。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" config-add-models --instance-root <INSTANCE_ROOT> --receipts <RECEIPTS> --expected <EXPECTED> --operation <OPERATION> [--window <WINDOW>]`
- Operator：`lyfk config add-models --instance-root <INSTANCE_ROOT> --receipts <RECEIPTS> --expected <EXPECTED> --operation <OPERATION> [--window <WINDOW>]`
- 副作用：生产状态变更（`production`）
- 执行：Linux root；`extended` 单条外部命令默认预算 1800 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockConfigurationCheck/v1`；退出政策 `document_exit_code`
- 参数：

  - `--instance-root`：实例配置根；必填；路径。
  - `--receipts`：候选代的推理节点回执目录；必填；路径。
  - `--expected`：当前活动配置的完整摘要；必填；字符串。
  - `--operation`：本次发布的唯一操作号；必填；字符串。
  - `--window`：排空、切换与验证窗口秒数，范围为 1 到 600；可选；整数；默认 `60`。

- 调用示例：

  - 替换现场值后运行：`lyfk config add-models --instance-root <INSTANCE> --receipts <RECEIPTS> --expected <EXPECTED> --operation <OPERATION>`
    - 值来源：操作号复用于本次中断重试。

### `node-status` — 核对本机角色

按本机身份选择实例角色，核对共享服务与本实例容器的实际镜像和状态。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" node-status [--instance-root <INSTANCE_ROOT>] [--plan <NODE_PLAN>]`
- Operator：`lyfk node status [--instance-root <INSTANCE_ROOT>] [--plan <NODE_PLAN>]`
- 副作用：只读（`read_only`）
- 执行：Linux root；`extended` 单条外部命令默认预算 1800 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockNodeServices/v1`；退出政策 `document_exit_code`
- 参数：

  - `--instance-root`：实例配置根；可选；路径。
  - `--plan`：只读核对一个冻结节点分片；可选；路径。

- 调用示例：

  - 替换现场值后运行：`lyfk node status --instance-root <INSTANCE>`
    - 值来源：按机器身份选择活动节点分片。

### `node-apply` — 安装或更新本机角色

按本机身份选择实例角色，核对共享服务与本实例容器的实际镜像和状态。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" node-apply --instance-root <INSTANCE_ROOT>`
- Operator：`lyfk node apply --instance-root <INSTANCE_ROOT>`
- 副作用：生产状态变更（`production`）
- 执行：Linux root；`extended` 单条外部命令默认预算 1800 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockNodeServices/v1`；退出政策 `document_exit_code`
- 参数：

  - `--instance-root`：实例配置根；必填；路径。

- 调用示例：

  - 替换现场值后运行：`lyfk node apply --instance-root <INSTANCE>`
    - 值来源：按机器身份选择活动节点分片。

### `node-remove` — 卸载本机角色

按本机身份选择实例角色，核对共享服务与本实例容器的实际镜像和状态。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" node-remove --instance-root <INSTANCE_ROOT>`
- Operator：`lyfk node remove --instance-root <INSTANCE_ROOT>`
- 副作用：生产状态变更（`production`）
- 执行：Linux root；`extended` 单条外部命令默认预算 1800 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockNodeServices/v1`；退出政策 `document_exit_code`
- 参数：

  - `--instance-root`：实例配置根；必填；路径。

- 调用示例：

  - 替换现场值后运行：`lyfk node remove --instance-root <INSTANCE>`
    - 值来源：按机器身份选择活动节点分片。

### `model-list` — 列出已登记模型

实例生成策略与任务快照分开，保存后新任务生效。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" model-list [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>]`
- Operator：`lyfk model list [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>]`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockModelConfiguration/v1`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。

- 调用示例：

  - 可直接运行：`lyfk model list`

### `model-show` — 查看实例模型配置

实例生成策略与任务快照分开，保存后新任务生效。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" model-show [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] --model-ref <MODEL_REF>`
- Operator：`lyfk model show [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] --model-ref <MODEL_REF>`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockModelConfiguration/v1`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。
  - `--model-ref`：model list 返回的模型引用；必填；字符串。

- 调用示例：

  - 替换现场值后运行：`lyfk model show --model-ref <MODEL>`
    - 值来源：从 model list 取得模型引用。

### `model-update` — 保存实例模型配置

实例生成策略与任务快照分开，保存后新任务生效。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" model-update [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] --model-ref <MODEL_REF> --file <FILE>`
- Operator：`lyfk model update [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] --model-ref <MODEL_REF> --file <FILE>`
- 副作用：生产状态变更（`production`）
- 执行：部署实例需 Linux root；本机实例按属主权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockModelConfiguration/v1`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。
  - `--model-ref`：model list 返回的模型引用；必填；字符串。
  - `--file`：完整 ModelConfigurationUpdate JSON，含 configuration 和 expected_revision；必填；路径。

- 调用示例：

  - 替换现场值后运行：`lyfk model update --model-ref <MODEL> --file <CONFIGURATION_JSON>`
    - 值来源：从 model show 的当前策略编辑，保留所见修订。

### `model-history` — 读取模型配置历史

实例生成策略与任务快照分开，保存后新任务生效。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" model-history [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] --model-ref <MODEL_REF> [--before <BEFORE>]`
- Operator：`lyfk model history [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] --model-ref <MODEL_REF> [--before <BEFORE>]`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockModelConfiguration/v1`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。
  - `--model-ref`：model list 返回的模型引用；必填；字符串。
  - `--before`：读取此修订之前的二十条记录；可选；整数。

- 调用示例：

  - 替换现场值后运行：`lyfk model history --model-ref <MODEL>`
    - 值来源：从 model list 取得模型引用。

### `model-restore` — 恢复历史模型参数

实例生成策略与任务快照分开，保存后新任务生效。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" model-restore [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] --model-ref <MODEL_REF> --revision <REVISION> --expected-revision <EXPECTED_REVISION>`
- Operator：`lyfk model restore [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] --model-ref <MODEL_REF> --revision <REVISION> --expected-revision <EXPECTED_REVISION>`
- 副作用：生产状态变更（`production`）
- 执行：部署实例需 Linux root；本机实例按属主权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockModelConfiguration/v1`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。
  - `--model-ref`：model list 返回的模型引用；必填；字符串。
  - `--revision`：恢复目标修订；必填；整数。
  - `--expected-revision`：model show 返回的当前修订；必填；整数。

- 调用示例：

  - 替换现场值后运行：`lyfk model restore --model-ref <MODEL> --revision <TARGET> --expected-revision <CURRENT>`
    - 值来源：恢复会追加新修订，原任务不变。

### `model-activate` — 切换新任务默认模型

实例生成策略与任务快照分开，保存后新任务生效。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" model-activate [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] --model-ref <MODEL_REF> --expected-model-ref <EXPECTED_MODEL_REF>`
- Operator：`lyfk model activate [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] --model-ref <MODEL_REF> --expected-model-ref <EXPECTED_MODEL_REF>`
- 副作用：生产状态变更（`production`）
- 执行：部署实例需 Linux root；本机实例按属主权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockModelConfiguration/v1`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。
  - `--model-ref`：model list 返回的模型引用；必填；字符串。
  - `--expected-model-ref`：当前新任务默认模型引用；必填；字符串。

- 调用示例：

  - 替换现场值后运行：`lyfk model activate --model-ref <MODEL> --expected-model-ref <CURRENT>`
    - 值来源：从 model list 取得当前选择。

### `model-prepare` — 准备新登记模型

实例生成策略与任务快照分开，保存后新任务生效。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" model-prepare [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>]`
- Operator：`lyfk model prepare [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>]`
- 副作用：生产状态变更（`production`）
- 执行：部署实例需 Linux root；本机实例按属主权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockModelConfiguration/v1`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。

- 调用示例：

  - 可直接运行：`lyfk model prepare`

### `plugins-list` — 列出实例插件

通过已绑定实例的私有控制端点管理插件；操作回执可按原 ID 查询。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" plugins-list [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] [--plugin <PLUGIN_ID>]`
- Operator：`lyfk plugins list [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] [--plugin <PLUGIN_ID>]`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockPluginManagement/v3`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。
  - `--plugin`：只查询指定插件，省略时查询本实例全部插件；可选；字符串。

- 调用示例：

  - 可直接运行：`lyfk plugins list`

### `plugins-status` — 查看插件状态

通过已绑定实例的私有控制端点管理插件；操作回执可按原 ID 查询。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" plugins-status [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] PLUGIN_ID`
- Operator：`lyfk plugins status [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] PLUGIN_ID`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockPluginManagement/v3`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。
  - `plugin_id`：plugins list 中的稳定插件身份；必填；字符串。

- 调用示例：

  - 替换现场值后运行：`lyfk plugins status <PLUGIN_ID>`
    - 值来源：使用本实例 plugins list 返回的稳定身份。

### `plugins-validate` — 验证插件配置

通过已绑定实例的私有控制端点管理插件；操作回执可按原 ID 查询。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" plugins-validate [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] [--plugin <PLUGIN_ID>]`
- Operator：`lyfk plugins validate [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] [--plugin <PLUGIN_ID>]`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockPluginManagement/v3`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。
  - `--plugin`：只查询指定插件，省略时查询本实例全部插件；可选；字符串。

- 调用示例：

  - 可直接运行：`lyfk plugins validate`

### `plugins-enable` — 启用插件

通过已绑定实例的私有控制端点管理插件；操作回执可按原 ID 查询。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" plugins-enable [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] PLUGIN_ID [--operation-id <OPERATION_ID>]`
- Operator：`lyfk plugins enable [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] PLUGIN_ID [--operation-id <OPERATION_ID>]`
- 副作用：生产状态变更（`production`）
- 执行：部署实例需 Linux root；本机实例按属主权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockPluginManagement/v3`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。
  - `plugin_id`：plugins list 中的稳定插件身份；必填；字符串。
  - `--operation-id`：重试沿用原操作 ID，关联同一次操作；可选；字符串。

- 调用示例：

  - 替换现场值后运行：`lyfk plugins enable <PLUGIN_ID>`
    - 值来源：使用本实例 plugins list 返回的稳定身份。

### `plugins-disable` — 停用插件

通过已绑定实例的私有控制端点管理插件；操作回执可按原 ID 查询。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" plugins-disable [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] PLUGIN_ID [--operation-id <OPERATION_ID>]`
- Operator：`lyfk plugins disable [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] PLUGIN_ID [--operation-id <OPERATION_ID>]`
- 副作用：生产状态变更（`production`）
- 执行：部署实例需 Linux root；本机实例按属主权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockPluginManagement/v3`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。
  - `plugin_id`：plugins list 中的稳定插件身份；必填；字符串。
  - `--operation-id`：重试沿用原操作 ID，关联同一次操作；可选；字符串。

- 调用示例：

  - 替换现场值后运行：`lyfk plugins disable <PLUGIN_ID>`
    - 值来源：使用本实例 plugins list 返回的稳定身份。

### `plugins-refresh` — 刷新插件资源

通过已绑定实例的私有控制端点管理插件；操作回执可按原 ID 查询。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" plugins-refresh [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] PLUGIN_ID [--operation-id <OPERATION_ID>]`
- Operator：`lyfk plugins refresh [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] PLUGIN_ID [--operation-id <OPERATION_ID>]`
- 副作用：生产状态变更（`production`）
- 执行：部署实例需 Linux root；本机实例按属主权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockPluginManagement/v3`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。
  - `plugin_id`：plugins list 中的稳定插件身份；必填；字符串。
  - `--operation-id`：重试沿用原操作 ID，关联同一次操作；可选；字符串。

- 调用示例：

  - 替换现场值后运行：`lyfk plugins refresh <PLUGIN_ID>`
    - 值来源：使用本实例 plugins list 返回的稳定身份。

### `plugins-operation` — 查询插件管理操作

通过已绑定实例的私有控制端点管理插件；操作回执可按原 ID 查询。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" plugins-operation [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] OPERATION_ID`
- Operator：`lyfk plugins operation [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] OPERATION_ID`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockPluginManagement/v3`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。
  - `operation_id`：先前返回的管理操作 ID；必填；字符串。

- 调用示例：

  - 替换现场值后运行：`lyfk plugins operation <OPERATION_ID>`
    - 值来源：使用管理提交返回的原操作 ID 查询。

### `plugins-configuration` — 读取插件实例配置

人工入口显示插件身份和配置修订；机器命令 plugins-configuration 返回完整非秘密策略 JSON。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" plugins-configuration [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] PLUGIN_ID`
- Operator：`lyfk plugins configuration [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] PLUGIN_ID`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockPluginManagement/v3`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。
  - `plugin_id`：plugins list 中的稳定插件身份；必填；字符串。

- 调用示例：

  - 替换现场值后运行：`lyfk plugins configuration <PLUGIN_ID>`
    - 值来源：使用本实例 plugins list 返回的稳定身份。

### `plugins-configure` — 保存插件实例配置

按预期修订保存配置。结果未知时，先用机器命令 plugins-configuration 读取完整配置并核对当前修订，避免重复提交。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" plugins-configure [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] PLUGIN_ID [--operation-id <OPERATION_ID>] --configuration-file <CONFIGURATION_FILE>`
- Operator：`lyfk plugins configure [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] PLUGIN_ID [--operation-id <OPERATION_ID>] --configuration-file <CONFIGURATION_FILE>`
- 副作用：生产状态变更（`production`）
- 执行：部署实例需 Linux root；本机实例按属主权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockPluginManagement/v3`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。
  - `plugin_id`：plugins list 中的稳定插件身份；必填；字符串。
  - `--operation-id`：关联可能发生的资源转换，不能复用已占用 ID；配置保存结果仍须核对当前修订；可选；字符串。
  - `--configuration-file`：PluginConfigurationUpdate JSON，含 expected_revision 和 configuration。OCR 配置按操作选择 ocr_activation 或 ocr_models；必填；路径。

- 调用示例：

  - 替换现场值后运行：`lyfk plugins configure <PLUGIN_ID> --configuration-file <JSON_FILE>`
    - 值来源：提供当前修订及所选操作的配置字段。保存结果与资源生效分别核对。

### `plugins-validate-draft` — 纯校验插件配置草稿

按当前修订和部署准入校验草稿，返回摘要与时间，不保存配置、读取凭据或建立连接。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" plugins-validate-draft [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] PLUGIN_ID --configuration-file <CONFIGURATION_FILE>`
- Operator：`lyfk plugins validate-draft [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] PLUGIN_ID --configuration-file <CONFIGURATION_FILE>`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockPluginManagement/v3`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。
  - `plugin_id`：plugins list 中的稳定插件身份；必填；字符串。
  - `--configuration-file`：PluginConfigurationUpdate JSON，含 expected_revision 和 configuration。OCR 配置按操作选择 ocr_activation 或 ocr_models；必填；路径。

- 调用示例：

  - 替换现场值后运行：`lyfk plugins validate-draft <PLUGIN_ID> --configuration-file <JSON_FILE>`
    - 值来源：提供当前修订及所选操作的配置字段。纯校验不保存草稿。

### `plugins-probe` — 探测 MCP 协议与目录元数据

使用草稿连接上游，只读取协议和目录元数据并保存回执，可按原操作 ID 查询。草稿和启用状态保持原样，全程不调用业务工具。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" plugins-probe [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] PLUGIN_ID [--operation-id <OPERATION_ID>] --configuration-file <CONFIGURATION_FILE>`
- Operator：`lyfk plugins probe [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>] PLUGIN_ID [--operation-id <OPERATION_ID>] --configuration-file <CONFIGURATION_FILE>`
- 副作用：生产状态变更（`production`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockPluginManagement/v3`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：明确选择本机应用运行根，与部署实例参数互斥；可选；路径。
  - `plugin_id`：plugins list 中的稳定插件身份；必填；字符串。
  - `--operation-id`：结果未知时按原 ID 查询回执；再次探测使用新的 ID；可选；字符串。
  - `--configuration-file`：PluginProbeDraft JSON，configuration 只含 connection、protocol、limits，外层含 expected_revision；必填；路径。

- 调用示例：

  - 替换现场值后运行：`lyfk plugins probe <PLUGIN_ID> --configuration-file <JSON_FILE>`
    - 值来源：提供当前修订和连接草稿。探测不保存或启用草稿。

### `plugins-register` — 登记新的 MCP 实例

实际变更须取得实例维护排他锁。中断后按原操作显式恢复，启动过程不会自动重放。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" plugins-register [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--preview] PLUGIN_ID --operation-id <OPERATION_ID> --expected-revision <EXPECTED_REVISION> [--expected-deployment-sha256 <EXPECTED_DEPLOYMENT_SHA256>] --deployment-file <TARGET_DEPLOYMENT_FILE>`
- Operator：`lyfk plugins register [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--preview] PLUGIN_ID --operation-id <OPERATION_ID> --expected-revision <EXPECTED_REVISION> [--expected-deployment-sha256 <EXPECTED_DEPLOYMENT_SHA256>] --deployment-file <TARGET_DEPLOYMENT_FILE>`
- 副作用：生产状态变更（`production`）
- 执行：Linux root；`extended` 单条外部命令默认预算 1800 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockPluginManagement/v3`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--preview`：只读预览，不暂存、不追加修订；可选；布尔开关，缺省为 false。
  - `plugin_id`：稳定 MCP 插件身份；必填；字符串。
  - `--operation-id`：本次登记的唯一操作 ID；必填；字符串。
  - `--expected-revision`：新增登记固定为 0，已有身份不能重复登记；必填；整数。
  - `--expected-deployment-sha256`：预览返回的完整规范部署摘要；执行时必填；可选；字符串。
  - `--deployment-file`：完整目标 schema 2 声明；其他插件的配置必须不变；必填；路径。

- 调用示例：

  - 替换现场值后运行：`lyfk plugins register <PLUGIN_ID> --operation-id <NEW_ID> --expected-revision <REVISION> --deployment-file <JSON_FILE> --preview`
    - 值来源：新增登记的 REVISION 为 0；预览无写入，执行要求停服和部署摘要匹配。

### `plugins-resume` — 显式恢复原插件登记操作

实际变更须取得实例维护排他锁。中断后按原操作显式恢复，启动过程不会自动重放。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" plugins-resume [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--preview] OPERATION_ID`
- Operator：`lyfk plugins resume [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--preview] OPERATION_ID`
- 副作用：生产状态变更（`production`）
- 执行：Linux root；`extended` 单条外部命令默认预算 1800 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockPluginManagement/v3`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--preview`：只读预览，不暂存、不追加修订；可选；布尔开关，缺省为 false。
  - `operation_id`：原登记操作 ID；必填；字符串。

- 调用示例：

  - 替换现场值后运行：`lyfk plugins resume <OPERATION_ID>`
    - 值来源：只恢复原回执记录的声明和策略，继续核对全部摘要。

### `tools-list` — 列出工具

列出当前软件支持的模型工具；机器输出可作为 diff 输入。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" tools-list`
- Operator：`lyfk tools list`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockToolCatalog/v2`；退出政策 `success`

- 调用示例：

  - 可直接运行：`lyfk tools list`

### `tools-describe` — 描述工具

查看工具输入、结果及操作策略。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" tools-describe TOOL_REF`
- Operator：`lyfk tools describe TOOL_REF`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockToolDescription/v2`；退出政策 `success`
- 参数：

  - `tool_ref`：稳定模型工具引用；必填；字符串。

- 调用示例：

  - 替换现场值后运行：`lyfk tools describe <TOOL_REF>`
    - 值来源：使用 tools list 返回的稳定引用，例如 calendar.query。

### `tools-validate` — 验证工具目录

复用生产编译和绑定检查，不启动业务资源；未选实例时只验证软件定义。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" tools-validate [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>]`
- Operator：`lyfk tools validate [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>]`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockToolValidation/v1`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：本地应用运行根；选择后同时核验实际绑定；可选；路径。

- 调用示例：

  - 可直接运行：`lyfk tools validate`

### `tools-status` — 查看实例工具状态

核验实际进程的装配样本并显示快照更新时间；不探测资源健康，也不评估成员权限。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" tools-status [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>]`
- Operator：`lyfk tools status [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>]`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockToolStatus/v1`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：本地应用运行根；可选；路径。

- 调用示例：

  - 可直接运行：`lyfk tools status`

### `tools-diff` — 比较工具目录

区分工具增删、契约、权限、策略和说明变化。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" tools-diff --from <FROM_FILE> --to <TO_FILE>`
- Operator：`lyfk tools diff --from <FROM_FILE> --to <TO_FILE>`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockToolDiff/v1`；退出政策 `success`
- 参数：

  - `--from`：原目录 JSON 文件；必填；路径。
  - `--to`：目标目录 JSON 文件；必填；路径。

- 调用示例：

  - 替换现场值后运行：`lyfk tools diff --from <OLD_CATALOG> --to <NEW_CATALOG>`
    - 值来源：使用源码机器命令 tools-list 输出的完整 JSON 文件；人工展示文本不能作为输入。

### `network-show` — 查看网络配置

展示配置来源及轻量运行证据，不探测外部网络。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" network-show [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>]`
- Operator：`lyfk network show [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--runtime-root <RUNTIME_ROOT>]`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockNetworkStatus/v1`；退出政策 `success`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--runtime-root`：本机应用运行根；与部署实例选择互斥；可选；路径。

- 调用示例：

  - 可直接运行：`lyfk network show`

### `entry-show` — 查看命令入口

核验命令名称及所属实例，不执行入口文件。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" entry-show [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--name <NAME>]`
- Operator：`lyfk entry show [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--name <NAME>]`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockDeploymentEntry/v1`；退出政策 `success`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--name`：查询指定命令名的占用情况；可选；字符串。

- 调用示例：

  - 可直接运行：`lyfk entry show`

### `profile-import` — 导入 Profile

把完整部署 env 安全折叠为稀疏 Profile。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" profile-import --env <ENV_FILE> --output <OUTPUT> --protected-instances-file <PROTECTED_INSTANCES_FILE> --knowledge-installation <KNOWLEDGE_INSTALLATION> [--command-name <COMMAND_NAME>] [--network-cidr <NETWORK_CIDR>]`
- Operator：无（仅 machine）
- 副作用：写入 Profile（`profile_write`）
- 执行：Linux root；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockDeploymentProfile/v4`；退出政策 `success`
- 参数：

  - `--env`：完整部署 env；必填；路径。
  - `--output`：稀疏 Profile 输出；必填；路径。
  - `--protected-instances-file`：显式登记其他受保护实例的只读清单绝对路径；必填；路径。
  - `--knowledge-installation`：知识库 root 安装记录的绝对路径；必填；路径。
  - `--command-name`：实例的宿主命令名；可选；字符串；默认 `lyfk`。
  - `--network-cidr`：正式实例私有 IPv4 /24 子网；省略时采用拓扑模板；可选；字符串。

- 调用示例：

  - 自动化调用（替换现场值）：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" profile-import --env <COMPLETE_ENV_FILE> --knowledge-installation <KNOWLEDGE_INSTALLATION> --output <PROFILE_OUTPUT> --protected-instances-file <PROTECTED_INSTANCES_FILE>`
    - 值来源：使用 root-only 绝对路径；输出父目录须已存在且目标文件不得已存在。

### `plan` — 生成发布计划

只读计算当前候选发布计划，不授予部署权限。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" plan --profile <PROFILE> --source-root <SOURCE_ROOT> [--package] --mode <candidate|production>`
- Operator：`lyfk release plan --profile <PROFILE> --source-root <SOURCE_ROOT> [--package]`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockDeploymentPlan/v6`、`lyraflockDeploymentPlan/v7`；退出政策 `success`
- 参数：

  - `--profile`：部署 Profile 路径；必填；路径。
  - `--source-root`：受管源码根；选择 --package 时为已解包标准包根；必填；路径。
  - `--package`：以标准包描述和预制镜像为输入，不要求 Git 检出；可选；布尔开关，缺省为 false。
  - `--mode`：计划模式；必填；字符串；可选值 `candidate`、`production`；Operator 固定为 `candidate`。

- 调用示例：

  - 替换现场值后运行：`lyfk release plan --profile <PROFILE_FILE> --source-root <STAGED_SOURCE_ROOT>`
    - 值来源：Profile 来自 profile-import；源码根是本次待验收的完整 release 快照。

### `candidate` — 执行候选

执行隔离候选、自检和受管清理。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" candidate --profile <PROFILE> --source-root <SOURCE_ROOT> [--package]`
- Operator：无（仅 machine）
- 副作用：候选资源变更（`candidate`）
- 执行：Linux root；`extended` 单条外部命令默认预算 1800 秒
- 交互：不强制 TTY；可能提示确认；预览合同 `lyraflockDeploymentPlan/v6`、`lyraflockDeploymentPlan/v7`；确认前缀 `APPLY_CANDIDATE_`；非交互确认通过 `DEPLOY_CONFIRMATION` 提供完整确认词
- 输出：文档；允许合同 `lyraflockDeploymentRun/v4`；退出政策 `success`
- 参数：

  - `--profile`：部署 Profile 路径；必填；路径。
  - `--source-root`：受管源码根；选择 --package 时为已解包标准包根；必填；路径。
  - `--package`：以标准包描述和预制镜像为输入，不要求 Git 检出；可选；布尔开关，缺省为 false。

- 调用示例：

  - 自动化调用（替换现场值）：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" candidate --profile <PROFILE_FILE> --source-root <STAGED_SOURCE_ROOT>`
    - 值来源：仅供机器接口流程；现场路径与同批发布计划保持一致。

### `candidate-abort` — 清理候选

按登记 journal 清理尚未进入正式发布的候选。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" candidate-abort --plan <PLAN>`
- Operator：`lyfk candidate-abort --plan <PLAN>`
- 副作用：候选资源变更（`candidate`）
- 执行：Linux root；`extended` 单条外部命令默认预算 1800 秒
- 交互：不强制 TTY；可能提示确认；确认前缀 `ABORT_CANDIDATE_`；非交互确认通过 `DEPLOY_CONFIRMATION` 提供完整确认词
- 输出：文档；允许合同 `lyraflockDeploymentRun/v4`；退出政策 `success`
- 参数：

  - `--plan`：已登记 plan 文件；真实路径由 lyfk status 或 lyfk history 展示；必填；路径。

- 调用示例：

  - 替换现场值后运行：`lyfk candidate-abort --plan <PLAN_FILE>`
    - 值来源：status 和 history 会显示真实计划路径；只使用对应候选的登记文件。

### `promote` — 正式发布

按已验收 plan 执行正式发布。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" promote --plan <PLAN>`
- Operator：无（仅 machine）
- 副作用：生产状态变更（`production`）
- 执行：Linux root；`extended` 单条外部命令默认预算 1800 秒
- 交互：不强制 TTY；可能提示确认；预览合同 `lyraflockDeploymentPromotionReadiness/v3`；确认前缀 `PROMOTE_`；非交互确认通过 `DEPLOY_CONFIRMATION` 提供完整确认词
- 输出：文档；允许合同 `lyraflockDeploymentRun/v4`；退出政策 `success`
- 参数：

  - `--plan`：已登记 plan 文件；真实路径由 lyfk status 或 lyfk history 展示；必填；路径。

- 调用示例：

  - 自动化调用（替换现场值）：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" promote --plan <PLAN_FILE>`
    - 值来源：仅供机器接口流程；使用候选验收产生的登记 plan 文件。

### `package-prepare` — 准备标准包

在稳定位置保存管理材料与固定选择，返回可查询和续作的准备记录。新安装使用受信源码 lyfk 或已核验标准包 lyfk 的未绑定入口；完整布局及 env/Profile 示例见 deploy/OPERATIONS.md 的人工部署说明。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" package-prepare --package-root <PACKAGE_ROOT> [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--env <ENV_FILE>] [--protected-instances-file <PROTECTED_INSTANCES_FILE>] [--knowledge-installation <KNOWLEDGE_INSTALLATION>] [--command-name <COMMAND_NAME>] [--network-cidr <NETWORK_CIDR>] [--root <INSTALLATION_ROOT>] [--directory-name <DIRECTORY_NAME>]`
- Operator：`lyfk package prepare --package-root <PACKAGE_ROOT> [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--env <ENV_FILE>] [--protected-instances-file <PROTECTED_INSTANCES_FILE>] [--knowledge-installation <KNOWLEDGE_INSTALLATION>] [--command-name <COMMAND_NAME>] [--network-cidr <NETWORK_CIDR>] [--root <INSTALLATION_ROOT>] [--directory-name <DIRECTORY_NAME>]`
- 副作用：准备安装材料（`preparation`）
- 执行：Linux root；`extended` 单条外部命令默认预算 1800 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockDeploymentPreparation/v1`；退出政策 `success`
- 参数：

  - `--package-root`：已解包且保持原描述与成员身份的标准包根；必填；路径。
  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--env`：新安装的完整部署 env；与 --profile 互斥；可选；路径。
  - `--protected-instances-file`：显式登记其他受保护实例的只读清单绝对路径；可选；路径。
  - `--knowledge-installation`：完整 env 导入必需的知识库 root 安装记录绝对路径；可选；路径。
  - `--command-name`：完整 env 导入的宿主命令名；省略时采用 lyfk；可选；字符串。
  - `--network-cidr`：正式实例私有 IPv4 /24 子网；省略时采用拓扑模板；可选；字符串。
  - `--root`：新安装的绝对根目录；可选；路径。
  - `--directory-name`：新安装的稳定实例目录名；可选；字符串。

- 调用示例：

  - 替换现场值后运行：`lyfk package prepare --package-root <PACKAGE_ROOT>`
    - 值来源：已安装入口沿用自身活动 Profile；更改配置时显式提供 --profile。未绑定源码或包入口另加 --deployment-root。

### `deploy` — 部署

完成候选、自检、发布资格与一次确认切换。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" deploy [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--source-root <SOURCE_ROOT>] [--package] [--preparation <PREPARATION_ID>]`
- Operator：`lyfk deploy [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--source-root <SOURCE_ROOT>] [--package] [--preparation <PREPARATION_ID>]`
- 副作用：生产状态变更（`production`）
- 执行：Linux root；`extended` 单条外部命令默认预算 1800 秒
- 交互：要求 TTY；可能提示确认；预览合同 `lyraflockDeploymentReleaseSummary/v4`；确认前缀 `PROMOTE_`
- 输出：文档；允许合同 `lyraflockDeploymentRun/v4`；退出政策 `success`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--source-root`：受管源码根；选择 --package 时为已解包标准包根；可选；路径。
  - `--package`：以标准包描述和预制镜像为输入，不要求 Git 检出；可选；布尔开关，缺省为 false。
  - `--preparation`：该实例已保存的容器包准备 ID；使用其固定包与 Profile；可选；字符串。

- 调用示例：

  - 替换现场值后运行：`lyfk deploy --source-root <STAGED_SOURCE_ROOT>`
    - 值来源：使用已安装实例入口并沿用活动 release 的冻结 Profile；源码入口还须显式选择部署根。
  - 替换现场值后运行：`lyfk deploy --profile <PROFILE_FILE> --source-root <STAGED_SOURCE_ROOT>`
    - 值来源：变更本实例配置时提供待发布 Profile；已安装入口只接受自身部署根。首次安装使用未绑定源码或包入口，具体命令见 deploy/OPERATIONS.md 的人工部署说明。
  - 替换现场值后运行：`lyfk deploy --preparation <PREPARATION_ID>`
    - 值来源：已安装入口续作自身实例的准备记录；未绑定源码或包入口须同时提供 --deployment-root，或直接使用 package prepare 回执的完整命令。不能混用另一组源码或配置。

### `status` — 查看状态

默认查询完整运行态；--quick 仅检查活动登记、容器、systemd 与存储绑定，并列出未采集范围。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" status [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--quick]`
- Operator：`lyfk status [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--quick]`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockDeploymentStatus/v4`、`lyraflockDeploymentQuickStatus/v2`；退出政策 `success`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--quick`：仅快速检查活动登记、容器、systemd 与存储绑定；可选；布尔开关，缺省为 false。

- 调用示例：

  - 可直接运行：`lyfk status`
  - 可直接运行：`lyfk status --quick`

### `history` — 查看历史

按更新时间查看当前登记发布历史。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" history [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--limit <LIMIT>]`
- Operator：`lyfk history [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--limit <LIMIT>]`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockDeploymentHistory/v1`；退出政策 `success`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--limit`：最多返回条数；可选；整数；默认 `20`。

- 调用示例：

  - 可直接运行：`lyfk history`

### `doctor` — 运行诊断

检查当前部署基础设施并返回稳定分级。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" doctor [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>]`
- Operator：`lyfk doctor [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>]`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockDeploymentDoctor/v1`；退出政策 `document_exit_code`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。

- 调用示例：

  - 可直接运行：`lyfk doctor`

### `logs` — 查看日志

读取或跟随部署容器、宿主工作台后端的日志。部署实例参数仅适用于容器。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" logs {backend,gateway,all,workbench} [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--tail <TAIL>] [--since <SINCE>] [--until <UNTIL>] [--follow] [--expand-success] [--trace-id <TRACE_ID>] [--after-cursor <AFTER_CURSOR>] [--color <auto|always|never>]`
- Operator：`lyfk logs {backend,gateway,all,workbench} [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--tail <TAIL>] [--since <SINCE>] [--until <UNTIL>] [--follow] [--expand-success] [--trace-id <TRACE_ID>] [--after-cursor <AFTER_CURSOR>] [--color <auto|always|never>]`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：事件流；允许合同 `lyraflockDeploymentLogEvent/v3`、`lyraflockWorkbenchJournalEvent/v1`；退出政策 `success`
- 参数：

  - `service`：部署容器、全部部署容器（all）或宿主工作台后端（workbench）；必填；字符串；可选值 `backend`、`gateway`、`all`、`workbench`。
  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--tail`：每个来源筛选前的最近行数；普通查看默认 200，按 Trace 查历史默认搜索时间窗；可选；整数。
  - `--since`：非零 h/m/s 降序整数组合（如 1h30m）或带时区 RFC3339 起点；可选；字符串。
  - `--until`：有限历史查询的带时区 RFC3339 终点；可选；字符串。
  - `--follow`：持续跟随；可选；布尔开关，缺省为 false。
  - `--expand-success`：人工有限查询逐条展示成功核权；可选；布尔开关，缺省为 false。
  - `--trace-id`：Trace 过滤；可选；字符串。
  - `--after-cursor`：工作台按号历史查询的续查游标；可选；字符串。
  - `--color`：人工颜色策略；可选；字符串；可选值 `auto`、`always`、`never`；默认 `auto`。

- 调用示例：

  - 可直接运行：`lyfk logs all`
  - 可直接运行：`lyfk logs workbench --follow`

### `evidence-query` — 查询证据

按 Trace 查询有界统一证据。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" evidence-query [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--otlp] --trace-id <TRACE_ID> [--since <SINCE>] [--until <UNTIL>] [--limit <LIMIT>]`
- Operator：`lyfk evidence query [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--otlp] --trace-id <TRACE_ID> [--since <SINCE>] [--until <UNTIL>] [--limit <LIMIT>]`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockEvidenceQuery/v7`、`lyraflockEvidenceOtlp/v1`；退出政策 `partial_collection`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--otlp`：输出同次查询的 OTLP/HTTP JSON 日志与 Span；可选；布尔开关，缺省为 false。
  - `--trace-id`：Trace ID；必填；字符串。
  - `--since`：查询起点：正整数 d/h/m/s 相对窗口或带时区 RFC3339；可选；字符串；默认 `24h`。
  - `--until`：查询终点：带时区 RFC3339；省略时以当前 UTC 为终点；可选；字符串。
  - `--limit`：最多返回事件数（1–1000）；可选；整数；默认 `500`。

- 调用示例：

  - 替换现场值后运行：`lyfk evidence query --trace-id <TRACE_ID>`
    - 值来源：从 API 的 X-Trace-Id 响应头或 lyfk logs 输出中的“链路”字段复制真实值。

### `evidence-summary` — 汇总证据

汇总有界时间窗的统一证据来源。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" evidence-summary [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--since <SINCE>] [--until <UNTIL>]`
- Operator：`lyfk evidence summary [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--since <SINCE>] [--until <UNTIL>]`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockEvidenceSummary/v7`；退出政策 `partial_collection`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--since`：查询起点：正整数 d/h/m/s 相对窗口或带时区 RFC3339；可选；字符串；默认 `24h`。
  - `--until`：查询终点：带时区 RFC3339；省略时以当前 UTC 为终点；可选；字符串。

- 调用示例：

  - 可直接运行：`lyfk evidence summary`

### `deployment-export` — 导出部署清单

读取当前实例的静态材料，受控保存现场清单；保存成功与部署健康分别表达。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" deployment-export [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--preparation <PREPARATION_ID>] [--output <OUTPUT>] [--stdout] [--observe]`
- Operator：`lyfk deployment-export [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] [--preparation <PREPARATION_ID>] [--output <OUTPUT>] [--stdout] [--observe]`
- 副作用：写入支持材料（`support_write`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockDeploymentExportReceipt/v1`、`lyraflockDeploymentExport/v1`；退出政策 `partial_collection`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--preparation`：只导出该实例的明确准备记录；无活动版本时可选唯一记录；可选；字符串。
  - `--output`：受控目录中的新绝对文件路径；省略时使用实例导出目录；可选；路径。
  - `--stdout`：将完整现场清单以 JSON 输出到标准输出，不保存文件；可选；布尔开关，缺省为 false。
  - `--observe`：附加一次有界快速观察；默认只读静态材料；可选；布尔开关，缺省为 false。

- 调用示例：

  - 可直接运行：`lyfk deployment-export`
    - 值来源：已安装入口导出自身实例；未绑定源码或包入口须显式提供 --profile 或 --deployment-root。

### `support-bundle` — 生成支持包

生成容量有界、凭据脱敏且不覆盖现有文件的支持包。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" support-bundle [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] --output <OUTPUT> [--trace-id <TRACE_ID>] [--since <SINCE>] [--until <UNTIL>]`
- Operator：`lyfk support-bundle [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] --output <OUTPUT> [--trace-id <TRACE_ID>] [--since <SINCE>] [--until <UNTIL>]`
- 副作用：写入支持材料（`support_write`）
- 执行：Linux root；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockSupportBundle/v3`；退出政策 `partial_collection`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--output`：不允许覆盖的输出文件；必填；路径。
  - `--trace-id`：可选 Trace ID；可选；字符串。
  - `--since`：查询起点：正整数 d/h/m/s 相对窗口或带时区 RFC3339；可选；字符串；默认 `24h`。
  - `--until`：查询终点：带时区 RFC3339；省略时以当前 UTC 为终点；可选；字符串。

- 调用示例：

  - 替换现场值后运行：`lyfk support-bundle --output <NEW_BUNDLE_FILE>`
    - 值来源：使用 root-only 目录中的新绝对路径；目标文件必须尚不存在。

### `storage-schema-status` — 查看存储结构状态

展示全部登记域的版本、结构摘要与发布声明版本；此查询不复核现场目录或授予发布资格。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" storage-schema-status [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>]`
- Operator：`lyfk storage schema-status [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>]`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockDeploymentStorageSchemaStatus/v3`；退出政策 `success`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。

- 调用示例：

  - 可直接运行：`lyfk storage schema-status`

### `rotation-status` — 查看轮换状态

查询证书与凭据材料的安全元数据状态。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" rotation-status [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>]`
- Operator：`lyfk rotation status [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>]`
- 副作用：只读（`read_only`）
- 执行：普通权限；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockDeploymentRotationStatus/v1`；退出政策 `success`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。

- 调用示例：

  - 可直接运行：`lyfk rotation status`

### `backup-list` — 列出备份

列出备份 catalog 和默认保留预览。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" backup-list [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>]`
- Operator：`lyfk backup list [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>]`
- 副作用：只读（`read_only`）
- 执行：Linux root；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockPostgresBackupCatalog/v1`；退出政策 `success`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。

- 调用示例：

  - 可直接运行：`lyfk backup list`

### `backup-verify` — 验证备份

真实解密验证指定备份组。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" backup-verify [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] --backup-set-ref <BACKUP_SET_REF>`
- Operator：`lyfk backup verify [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>] --backup-set-ref <BACKUP_SET_REF>`
- 副作用：只读（`read_only`）
- 执行：Linux root；`extended` 单条外部命令默认预算 1800 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockPostgresBackupVerification/v1`；退出政策 `success`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。
  - `--backup-set-ref`：备份组安全引用；必填；字符串。

- 调用示例：

  - 替换现场值后运行：`lyfk backup verify --backup-set-ref <BACKUP_SET_REF>`
    - 值来源：先运行 lyfk backup list，再从“保留”项复制真实备份引用。

### `backup-prune-preview` — 预览备份清理

生成备份保留与删除预览。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" backup-prune-preview [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>]`
- Operator：无（仅 machine）
- 副作用：只读（`read_only`）
- 执行：Linux root；`query` 单条外部命令默认预算 60 秒
- 交互：不强制 TTY；无确认提示
- 输出：文档；允许合同 `lyraflockPostgresBackupCatalog/v1`；退出政策 `success`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。

- 调用示例：

  - 自动化调用（替换现场值）：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" backup-prune-preview --deployment-root <DEPLOYMENT_ROOT>`
    - 值来源：从目标实例 lyfk entry show 的“部署根”字段复制绝对路径。

### `backup-prune` — 清理旧备份

验证最新保留制品并按 catalog 摘要清理旧备份。

- Canonical：`"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" backup-prune [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>]`
- Operator：`lyfk backup prune [--profile <PROFILE>] [--deployment-root <DEPLOYMENT_ROOT>]`
- 副作用：生产状态变更（`production`）
- 执行：Linux root；`extended` 单条外部命令默认预算 1800 秒
- 交互：不强制 TTY；可能提示确认；预览合同 `lyraflockPostgresBackupCatalog/v1`；确认前缀 `PRUNE_BACKUPS_`；非交互确认通过 `DEPLOY_CONFIRMATION` 提供完整确认词
- 输出：文档；允许合同 `lyraflockPostgresBackupPrune/v1`；退出政策 `success`
- 参数：

  - `--profile`：选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置；可选；路径。
  - `--deployment-root`：显式选择实例部署根；已安装入口固定绑定自身根；可选；路径。

- 调用示例：

  - 可直接运行：`lyfk backup prune`
    - 值来源：先预览并确认目录摘要；仅有保留组时仍在锁内核验，成功后返回零删除回执。
