<!-- GENERATED: scripts.docs.sync_configuration_reference; DO NOT EDIT -->
# 应用运行配置完整参考

应用进程将环境变量读入扁平、不可变的 `Settings`。下表按用途列出字段，部署部分列出 Profile 输入、Plan 派生项以及 Secret、TLS 和公开身份绑定。运行时只接受规范 `LYRAFLOCK_AI_*` 环境变量。`SECRET_FILE_REFERENCE` 字段只承载私密文件路径，不承载 Secret 内容。未知项目键、未登记别名、非有限浮点数和互斥开关冲突均启动失败。

启动器必须显式提供绝对 `application_root`。`_FILE` 相对路径先在该根内展开，再通过统一私密文件读取边界校验链接、硬链接、owner、POSIX mode 或 Windows ACL 及打开前后文件身份；Settings 中全部非空 `PATH` 字段由 `local_path` 元数据在组合根一次冻结为绝对路径，相对点段不得逃逸应用根。显式绝对路径可指向 `/run/secrets` 等受管挂载。基础设施只消费已经冻结的绝对路径。

Linux 容器部署的全部宿主 Secret 文件使用同一权限合同：文件为 `10001:10001/0400`，直接父目录为 `0:10001/0710`；全部祖先必须无链接、不可由 group/other 写入，并可由固定运行身份按实际 owner/group/other execute 位安全遍历。该父目录只开放 group execute，不开放目录枚举；root wrapper 降权后的存储进程因此读取原密钥文件，不复制 Secret。

`python start.py --show-config` 输出设置及来源。凭据通过受管文件绑定，展示的路径也需妥善保管。

`./lyfk network show` 汇总当前实例的网络、来源和运行证据，仅用于核对配置。实际连接状态按[运维手册](../../deploy/OPERATIONS.md)验证。

原生 systemd 安装从 root 持有且权限为 `0600` 的 `EnvironmentFile` 读取已登记的设置。账号、会话、OCR 与上传按数据库角色绑定。浏览器通过 HTTPS 访问同源工作台。详见[安装说明](../../deploy/workbench_host/README.md)。

普通操作员字段列在 `deploy/env.template` 中，由 Compose 传给后端。Compose 管理字段取自固定值、共享配置或 Secret 挂载。运行时专用字段不在容器部署中暴露。部署预检核对当前 release 的 `deploy/.env` 是否缺少必填键或含有未知键，并检查管理值的来源、服务加固、端口和 Secret 挂载权限。

## 部署 Profile 控制面

`lyraflockDeploymentProfile/v4` 保存操作者提供的部署配置。`profile` 字段会写入 resolved env，`profile_only` 字段只供 plan 派生路径或文件绑定。应用配置见后面的 Settings 字段表。必填字段须显式提供，可选字段只在覆盖默认值时填写。Profile 中出现未知键、重复键或 Plan 派生键时，导入失败。

| 环境变量                          | Profile 作用域 | 必填 | 值类型               |
|-----------------------------------|----------------|------|----------------------|
| `DEPLOYMENT_PROFILE_SCHEMA`       | `profile_only` | 是   | `opaque`             |
| `DEPLOYMENT_ROOT`                 | `profile_only` | 是   | `absolute_path`      |
| `DEPLOY_COMMAND_NAME`             | `profile_only` | 是   | `opaque`             |
| `DEPLOY_NETWORK_CIDR`             | `profile_only` | 是   | `opaque`             |
| `AI_INSTANCE_ROOT`                | `profile`      | 是   | `absolute_path`      |
| `DEPLOY_SECRET_ROOT`              | `profile_only` | 是   | `absolute_path`      |
| `DEPLOY_EDGE_TLS_ROOT`            | `profile_only` | 是   | `absolute_path`      |
| `DEPLOY_KNOWLEDGE_INSTALLATION`   | `profile_only` | 是   | `absolute_file_path` |
| `DEPLOY_PROTECTED_INSTANCES_FILE` | `profile_only` | 是   | `absolute_file_path` |
| `PLUGIN_CONFIGURATION_HOST_FILE`  | `profile`      | 是   | `absolute_file_path` |
| `APP_PUBLIC_BINDINGS`             | `profile`      | 是   | `public_bindings`    |
| `EDGE_ALLOWED_SOURCE_CIDRS`       | `profile`      | 是   | `ipv4_networks`      |
| `OFFLINE_ASSET_ROOT`              | `profile_only` | 否   | `absolute_path`      |
| `GO_MODULE_PROXY_URL`             | `profile`      | 否   | `build_source`       |

Profile 必须显式填写 `DEPLOY_KNOWLEDGE_INSTALLATION`，引用受管知识库安装记录。导入时登记路径，计划阶段核验安装身份和读取能力。该输入不注入应用环境，已登记计划从自身 release 核验冻结绑定，恢复不从当前安装重建。

## Plan 派生配置

这些键禁止出现在 Profile。plan 从源码、发布身份、活动状态、拓扑、目录契约和构建配方唯一派生，并在 candidate、promote 与 rollback 前复核摘要。`deploy/env.template` 只声明对应空键，Compose 不提供默认值；直接使用模板会失败关闭。

| 环境变量                          | 派生语义                    | 进入 backend 环境 |
|-----------------------------------|-----------------------------|-------------------|
| `PLUGIN_CONFIGURATION_HOST_ROOT`  | `plugin_configuration_root` | 否                |
| `APP_BUILD_COMMIT`                | `build_commit`              | 否                |
| `APP_BUILD_TIME`                  | `build_time`                | 否                |
| `APP_BUILD_RECIPE_DIGEST`         | `build_recipe_digest`       | 否                |
| `APP_IMAGE_TAG`                   | `image_tag`                 | 否                |
| `APP_COMPOSE_PROJECT_NAME`        | `compose_project`           | 否                |
| `DEPLOYMENT_INSTANCE_ID`          | `deployment_instance_id`    | 否                |
| `APP_BACKEND_IPV4_ADDRESS`        | `backend_ipv4`              | 否                |
| `APP_GATEWAY_IPV4_ADDRESS`        | `gateway_ipv4`              | 否                |
| `APP_NETWORK_CIDR`                | `network_cidr`              | 否                |
| `AI_APPLICATION_STATE_HOST_DIR`   | `application_state`         | 否                |
| `LYRAFLOCK_AI_STORAGE_GENERATION` | `storage_generation`        | 是                |

## Secret 文件绑定

下表是宿主路径键、Settings 字段、容器 `_FILE` 键、Compose Secret 与规范文件名的唯一投影。Profile 通过 `DEPLOY_SECRET_ROOT` 指定共享凭据根；数据库角色与备份治理密钥位于 `AI_INSTANCE_ROOT` 下的实例控制目录。plan 按 `DeploymentSecretBinding` 声明的归属和规范文件名派生具体宿主路径。

| 内容角色              | Settings 字段                       | 宿主环境键                           | 容器环境键                                       | Compose source/target                                   | 规范文件名                 | 可为空 |
|-----------------------|-------------------------------------|--------------------------------------|--------------------------------------------------|---------------------------------------------------------|----------------------------|--------|
| `postgres_profile`    | `conversation_postgres_secret_file` | `APP_CORE_POSTGRES_HOST_FILE`        | `LYRAFLOCK_AI_CONVERSATION_POSTGRES_SECRET_FILE` | `app_core_postgres` / `app_core_postgres`               | `app_core_postgres`        | 否     |
| `postgres_profile`    | `wb_identity_postgres_secret_file`  | `WB_IDENTITY_POSTGRES_HOST_FILE`     | `LYRAFLOCK_AI_WB_IDENTITY_POSTGRES_SECRET_FILE`  | `wb_identity_postgres` / `wb_identity_postgres`         | `wb_identity_postgres`     | 否     |
| `postgres_profile`    | `wb_upload_postgres_secret_file`    | `WB_UPLOAD_POSTGRES_HOST_FILE`       | `LYRAFLOCK_AI_WB_UPLOAD_POSTGRES_SECRET_FILE`    | `wb_upload_postgres` / `wb_upload_postgres`             | `wb_upload_postgres`       | 否     |
| `postgres_profile`    | `wb_ocr_postgres_secret_file`       | `WB_OCR_POSTGRES_HOST_FILE`          | `LYRAFLOCK_AI_WB_OCR_POSTGRES_SECRET_FILE`       | `wb_ocr_postgres` / `wb_ocr_postgres`                   | `wb_ocr_postgres`          | 否     |
| `backup_key`          | `storage_backup_key_file`           | `STORAGE_BACKUP_KEY_HOST_FILE`       | `LYRAFLOCK_AI_STORAGE_BACKUP_KEY_FILE`           | `storage_backup_key` / `storage_backup_key`             | `storage_backup.key`       | 否     |
| `provider_credential` | `model_gateway_credential_file`     | `MODEL_GATEWAY_CREDENTIAL_HOST_FILE` | `LYRAFLOCK_AI_MODEL_GATEWAY_CREDENTIAL_FILE`     | `model_gateway_credential` / `model_gateway_credential` | `model_gateway_credential` | 是     |

## TLS 文件绑定

Profile 只维护 `DEPLOY_EDGE_TLS_ROOT`；证书、私钥的规范文件名、容器目标和权限均由 `DeploymentTlsBinding` 派生。宿主监听地址与端口只供部署控制面使用，不进入服务环境。

| 角色          | 宿主环境键                       | 容器目标                                | 规范文件名   | 宿主 owner    | 宿主 mode |
|---------------|----------------------------------|-----------------------------------------|--------------|---------------|-----------|
| `certificate` | `EDGE_TLS_SERVER_CERT_HOST_FILE` | `/run/lyraflock-ai-edge-tls/server.crt` | `server.crt` | `0:0`         | `0444`    |
| `private_key` | `EDGE_TLS_SERVER_KEY_HOST_FILE`  | `/run/lyraflock-ai-edge-tls/server.key` | `server.key` | `10001:10001` | `0400`    |

外部调用方使用的 IPv4 由独立公共身份文档登记；它既不是宿主本地监听地址，也不挂载到 backend 或 gateway。plan 只冻结规范内容摘要，证书检查与 TLS 探针读取实际值。

| Schema                           | 规范文件名             | 宿主 owner | 宿主 mode | 最大字节数 |
|----------------------------------|------------------------|------------|-----------|------------|
| `lyraflockEdgePublicIdentity/v2` | `server.identity.json` | `0:0`      | `0400`    | `1024`     |

## Server

| 环境变量                                 | 类型                                              | 默认值         | 合法值与格式                                                                                               | 单位       | 职责                                                                | 来源        | 容器部署                 |
|------------------------------------------|---------------------------------------------------|----------------|------------------------------------------------------------------------------------------------------------|------------|---------------------------------------------------------------------|-------------|--------------------------|
| `LYRAFLOCK_AI_BIND_HOST`                 | `str`                                             | `localhost`    | 非空主机名或不带方括号/端口的 IP 字面量；不得含空白、scheme 或路径                                         | —          | Uvicorn 监听主机；部署可显式配置非 loopback 地址                    | 环境 / 默认 | Compose 受管注入         |
| `LYRAFLOCK_AI_PORT`                      | `int`                                             | `8000`         | ≥ 1；≤ 65535                                                                                               | TCP 端口号 | Uvicorn HTTP 监听端口                                               | 环境 / 默认 | Compose 受管注入         |
| `LYRAFLOCK_AI_DEPLOY_PLATFORM`           | `str`                                             | `local`        | 1–128 字符脱敏短标签；不得含空白、URL scheme、正反斜杠或路径                                               | —          | 部署平台脱敏标签                                                    | 环境 / 默认 | Compose 受管注入         |
| `LYRAFLOCK_AI_DEPLOY_PROFILE`            | `str`                                             | `local`        | 1–128 字符脱敏短标签；不得含空白、URL scheme、正反斜杠或路径                                               | —          | 部署配置脱敏标签                                                    | 环境 / 默认 | Compose 受管注入         |
| `LYRAFLOCK_AI_LOG_LEVEL`                 | `Literal['critical', 'error', 'warning', 'info']` | `info`         | 仅允许 `critical`、`error`、`warning`、`info`                                                              | —          | 应用日志级别                                                        | 环境 / 默认 | 容器不暴露               |
| `LYRAFLOCK_AI_APP_NAME`                  | `str`                                             | `通用智能助手` | Unicode 字符串；当前 Settings 不附加长度或字符集限制                                                       | —          | 应用展示名称                                                        | 环境 / 默认 | 容器不暴露               |
| `LYRAFLOCK_AI_APP_VERSION`               | `str`                                             | `1.0.0`        | 必须精确等于 release/current.json 派生的当前制品版本；任何覆盖漂移均启动失败                               | —          | 应用版本                                                            | 环境 / 默认 | 容器不暴露               |
| `LYRAFLOCK_AI_SERVICE_CODE`              | `str`                                             | `lyraflock`    | 最短 1；最长 80；必须通过公开健康字段的 SafeRef 安全校验                                                   | —          | 脱敏服务标识                                                        | 环境 / 默认 | 容器不暴露               |
| `LYRAFLOCK_AI_ENVIRONMENT`               | `str`                                             | `local`        | 1–128 字符脱敏短标签；不得含空白、URL scheme、正反斜杠或路径                                               | —          | 运行环境标签                                                        | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_BUILD_COMMIT`              | `str`                                             | `local`        | 空值规范化为 local；否则完整值必须通过公开健康字段的 SafeRef 安全校验                                      | —          | 构建提交号                                                          | 环境 / 默认 | Compose 受管注入         |
| `LYRAFLOCK_AI_BUILD_TIME`                | `str`                                             | `空`           | 最长 80；空，或去除首尾空白后不含 URL scheme 与路径分隔符的构建时间文本                                    | —          | 构建时间                                                            | 环境 / 默认 | Compose 受管注入         |
| `LYRAFLOCK_AI_RELOAD`                    | `bool`                                            | `False`        | 布尔输入：true/false、1/0、yes/no、on/off、y/n、t/f（不区分大小写）                                        | —          | 内置 Uvicorn 热重载固定禁用；源码变更通过外部进程重启并重新冻结配置 | 环境 / 默认 | 容器不暴露               |
| `LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE` | `str`                                             | `空`           | 空表示未配置插件部署声明；非空为受管插件 JSON 文件路径，相对路径按显式应用根解析且不能越界，秘密只保存引用 | —          | 插件服务绑定及凭证引用；启用状态和可编辑参数由实例持久化策略持有    | 环境 / 默认 | Compose 受管注入         |

## Conversation

| 环境变量                                                   | 类型                                  | 默认值   | 合法值与格式                                                        | 单位       | 职责                                                                              | 来源        | 容器部署                 |
|------------------------------------------------------------|---------------------------------------|----------|---------------------------------------------------------------------|------------|-----------------------------------------------------------------------------------|-------------|--------------------------|
| `LYRAFLOCK_AI_CONVERSATION_LIST_DEFAULT_LIMIT`             | `int`                                 | `50`     | ≥ 1；≤ 100                                                          | 会话条数   | 会话列表默认窗口大小                                                              | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_CONVERSATION_LIST_MAX_LIMIT`                 | `int`                                 | `100`    | ≥ 1；≤ 100                                                          | 会话条数   | 会话列表最大窗口大小                                                              | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_CONVERSATION_DETAIL_DEFAULT_MESSAGE_LIMIT`   | `int`                                 | `100`    | ≥ 1；≤ 200                                                          | 消息条数   | 会话详情默认消息窗口大小                                                          | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT`       | `int`                                 | `200`    | ≥ 1；≤ 200                                                          | 消息条数   | 会话详情最大消息窗口大小                                                          | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_MESSAGE_ACCOUNT_RATE_LIMIT_PER_MINUTE`       | `int`                                 | `60`     | ≥ 1；≤ 10000                                                        | 请求/分钟  | 同一账号每分钟发送的消息总数，包含协作分支                                        | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_MESSAGE_CONVERSATION_RATE_LIMIT_PER_MINUTE`  | `int`                                 | `20`     | ≥ 1；≤ 10000                                                        | 请求/分钟  | 单会话消息分钟限额                                                                | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_MESSAGE_RATE_WINDOW_SECONDS`                 | `int`                                 | `60`     | ≥ 60；≤ 60                                                          | 秒         | 消息每分钟配额的固定统计窗口秒数                                                  | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_WORKBENCH_AGENTS_ENABLED`                    | `bool`                                | `True`   | 布尔输入：true/false、1/0、yes/no、on/off、y/n、t/f（不区分大小写） | —          | 工作台智能体目录及新智能体任务。关闭前须排空协作组，历史结果仍按原智能体权限核验  | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_WORKBENCH_COLLABORATION_MODE`                | `Literal['paused', 'manual', 'auto']` | `auto`   | 仅允许 `paused`、`manual`、`auto`                                   | —          | 新协作受理范围。paused 只处理已有组，manual 允许新手动任务，auto 同时允许自动规划 | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_WORKBENCH_CONVERSATION_ACTIVE_TASKS`         | `int`                                 | `4`      | ≥ 0；≤ 32                                                           | 任务数     | 工作台单会话活动任务上限，零表示关闭新并行受理                                    | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_WORKBENCH_ACCOUNT_ACTIVE_TASKS`              | `int`                                 | `6`      | ≥ 1；≤ 128                                                          | 任务数     | 工作台单账号活动任务上限，含排队、执行和等待补答的任务                            | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_MESSAGE_GLOBAL_CONCURRENCY_LIMIT`            | `int`                                 | `4`      | ≥ 1；≤ 1000                                                         | 并发执行数 | 全服务消息并发上限                                                                | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_MESSAGE_CONVERSATION_CONCURRENCY_LIMIT`      | `int`                                 | `1`      | ≥ 1；≤ 1                                                            | 并发执行数 | 单会话消息并发上限                                                                | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_MESSAGE_CONCURRENCY_LEASE_SECONDS`           | `int`                                 | `120`    | ≥ 1；≤ 3600                                                         | 秒         | 消息并发租约秒数                                                                  | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_MESSAGE_IDEMPOTENCY_RETENTION_SECONDS`       | `int`                                 | `604800` | ≥ 604800；≤ 604800                                                  | 秒         | 完成或失败消息幂等记录固定保留 7 天                                               | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_MESSAGE_LEASE_HEARTBEAT_SECONDS`             | `int`                                 | `30`     | ≥ 1；≤ 1200                                                         | 秒         | 消息租约心跳秒数                                                                  | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_MESSAGE_IDEMPOTENCY_IN_PROGRESS_TTL_SECONDS` | `int`                                 | `180`    | ≥ 30；≤ 7200                                                        | 秒         | 处理中幂等记录失效秒数                                                            | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_MESSAGE_EXECUTION_DEADLINE_SECONDS`          | `int`                                 | `45`     | ≥ 1；≤ 600                                                          | 秒         | 消息受理及回执提交的请求截止秒数                                                  | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_CONVERSATION_DELETED_RETENTION_SECONDS`      | `int`                                 | `604800` | ≥ 604800；≤ 604800                                                  | 秒         | 软删除会话自动清理前固定保留 7 天；允许显式永久删除                               | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_CONVERSATION_MAX_MESSAGES`                   | `int`                                 | `2000`   | ≥ 1；≤ 100000                                                       | 消息条数   | 单会话消息数量上限                                                                | 环境 / 默认 | `env.template` + Compose |

## Storage

| 环境变量                                            | 类型    | 默认值                                | 合法值与格式                                                                      | 单位        | 职责                                                            | 来源                        | 容器部署                 |
|-----------------------------------------------------|---------|---------------------------------------|-----------------------------------------------------------------------------------|-------------|-----------------------------------------------------------------|-----------------------------|--------------------------|
| `LYRAFLOCK_AI_CONVERSATION_POSTGRES_SECRET_FILE`    | `str`   | `.local_secrets/app_core_postgres`    | 非空本地路径且不得为 URL；相对路径按显式 application_root 展开并禁止越界          | —           | 会话与任务 PostgreSQL 专用角色的私密配置文件                    | 私密文件路径（环境 / 默认） | Compose 受管注入         |
| `LYRAFLOCK_AI_WB_IDENTITY_POSTGRES_SECRET_FILE`     | `str`   | `.local_secrets/wb_identity_postgres` | 非空本地路径且不得为 URL；相对路径按显式 application_root 展开并禁止越界          | —           | 账户和组织 PostgreSQL 专用角色的私密配置文件                    | 私密文件路径（环境 / 默认） | Compose 受管注入         |
| `LYRAFLOCK_AI_WB_UPLOAD_POSTGRES_SECRET_FILE`       | `str`   | `.local_secrets/wb_upload_postgres`   | 非空本地路径且不得为 URL；相对路径按显式 application_root 展开并禁止越界          | —           | 附件与上传 PostgreSQL 专用角色的私密配置文件                    | 私密文件路径（环境 / 默认） | Compose 受管注入         |
| `LYRAFLOCK_AI_WB_OCR_POSTGRES_SECRET_FILE`          | `str`   | `.local_secrets/wb_ocr_postgres`      | 非空本地路径且不得为 URL；相对路径按显式 application_root 展开并禁止越界          | —           | 文字识别 PostgreSQL 专用角色的私密配置文件                      | 私密文件路径（环境 / 默认） | Compose 受管注入         |
| `LYRAFLOCK_AI_STORAGE_GENERATION`                   | `str`   | `storage_generation_local`            | 1–128 字符且以 ASCII 字母数字开头；后续仅允许字母数字、点、下划线、波浪线或连字符 | —           | 认证、会话等 Schema 共同绑定的受控存储代次引用                  | 环境 / 默认                 | Compose 受管注入         |
| `LYRAFLOCK_AI_STORAGE_MAX_BYTES`                    | `int`   | `4294967296`                          | ≥ 268435456                                                                       | 字节        | PostgreSQL 当前应用数据库大小的配置上限，单位字节               | 环境 / 默认                 | `env.template` + Compose |
| `LYRAFLOCK_AI_STORAGE_WARNING_RATIO`                | `float` | `0.8`                                 | > 0.0；< 1.0                                                                      | 比例（0–1） | 存储容量告警比例                                                | 环境 / 默认                 | `env.template` + Compose |
| `LYRAFLOCK_AI_STORAGE_BLOCK_RATIO`                  | `float` | `0.95`                                | > 0.0；≤ 1.0                                                                      | 比例（0–1） | 存储容量阻写比例                                                | 环境 / 默认                 | `env.template` + Compose |
| `LYRAFLOCK_AI_STORAGE_DISK_WARNING_FREE_BYTES`      | `int`   | `2147483648`                          | ≥ 134217728                                                                       | 字节        | 宿主卷剩余空间告警字节数                                        | 环境 / 默认                 | `env.template` + Compose |
| `LYRAFLOCK_AI_STORAGE_DISK_BLOCK_FREE_BYTES`        | `int`   | `1073741824`                          | ≥ 67108864                                                                        | 字节        | 宿主卷剩余空间阻写字节数                                        | 环境 / 默认                 | `env.template` + Compose |
| `LYRAFLOCK_AI_STORAGE_DISK_WARNING_FREE_RATIO`      | `float` | `0.1`                                 | > 0.0；< 1.0                                                                      | 比例（0–1） | 宿主卷剩余空间告警比例                                          | 环境 / 默认                 | `env.template` + Compose |
| `LYRAFLOCK_AI_STORAGE_DISK_BLOCK_FREE_RATIO`        | `float` | `0.05`                                | > 0.0；< 1.0                                                                      | 比例（0–1） | 宿主卷剩余空间阻写比例                                          | 环境 / 默认                 | `env.template` + Compose |
| `LYRAFLOCK_AI_STORAGE_MAINTENANCE_INTERVAL_SECONDS` | `int`   | `3600`                                | ≥ 60；≤ 86400                                                                     | 秒          | 存储维护任务执行间隔秒数                                        | 环境 / 默认                 | `env.template` + Compose |
| `LYRAFLOCK_AI_STORAGE_MAINTENANCE_BATCH_SIZE`       | `int`   | `100`                                 | ≥ 1；≤ 100                                                                        | 会话/批     | 单批清理会话数量                                                | 环境 / 默认                 | `env.template` + Compose |
| `LYRAFLOCK_AI_STORAGE_MAINTENANCE_MAX_BATCHES`      | `int`   | `10`                                  | ≥ 1；≤ 10                                                                         | 批/轮       | 单轮维护最大批次数                                              | 环境 / 默认                 | `env.template` + Compose |
| `LYRAFLOCK_AI_STORAGE_BACKUP_KEY_FILE`              | `str`   | `.local_secrets/storage_backup.key`   | 非空本地路径且不得为 URL；相对路径按显式 application_root 展开并禁止越界          | —           | 32 字节 PostgreSQL 备份与会话删除墓碑账本共用的加密密钥文件路径 | 私密文件路径（环境 / 默认） | Compose 受管注入         |

## Model

| 环境变量                                       | 类型    | 默认值 | 合法值与格式                                                                                                                                                | 单位           | 职责                                                                                                                             | 来源                        | 容器部署                 |
|------------------------------------------------|---------|--------|-------------------------------------------------------------------------------------------------------------------------------------------------------------|----------------|----------------------------------------------------------------------------------------------------------------------------------|-----------------------------|--------------------------|
| `LYRAFLOCK_AI_MODEL_GATEWAY_ADDITIONAL_MODELS` | `str`   | `空`   | 空值或最多 31 个额外模型的 JSON 数组，编码上限 64 KiB；同一提供方及模型名只能登记一次                                                                       | —              | 其他已登记的对话模型 JSON 数组，每项包含 provider_ref、provider_options 和可选凭据文件或静态参数                                 | 环境 / 默认                 | `env.template` + Compose |
| `LYRAFLOCK_AI_MODEL_GATEWAY_MAX_CONCURRENCY`   | `int`   | `1`    | ≥ 1；≤ 64                                                                                                                                                   | 个调用         | 同一模型资源的实际并发槽位数；应用、评测与受管容量清单必须一致，变更前排空服务                                                   | 环境 / 默认                 | `env.template` + Compose |
| `LYRAFLOCK_AI_MODEL_RESOURCE_LOCK_DIRECTORY`   | `str`   | `空`   | 未配置模型时可留空；已配置模型仅在容量为 1 且无独立评测进程的本地运行中可留空；受管部署提供 root 持有的绝对资源锁目录                                       | —              | 工作台、正式应用与评测共用的模型资源锁目录；无秘密内容，调用方不能创建或替换文件                                                 | 环境 / 默认                 | `env.template` + Compose |
| `LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_REF`      | `str`   | `空`   | 空，或以小写字母开头、仅含小写字母/数字/下划线并以 _v<正整数> 结尾的版本化引用                                                                              | —              | 日常问答模型的版本化 provider 实现引用；空值禁用真实模型                                                                         | 环境 / 默认                 | `env.template` + Compose |
| `LYRAFLOCK_AI_MODEL_GATEWAY_CREDENTIAL_FILE`   | `str`   | `空`   | 空，或不含 URL scheme、NUL/换行的本地文件路径；相对路径按显式 application_root 展开并禁止越界                                                               | —              | 日常问答 provider 私密凭证文件；是否允许或必需由注册项声明，只接受文件引用                                                       | 私密文件路径（环境 / 默认） | Compose 受管注入         |
| `LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_OPTIONS`  | `str`   | `空`   | 关闭时必须为空；启用时最多 32 个分号分隔 key=value：key 为最长 64 字符的安全小写 token，value 非空、不含分号/控制字符且最长 1024 字符；所选实现拒绝未知 key | —              | 提供方部署参数；vLLM 仅接受服务和容量绑定，生成策略由实例模型档位管理                                                            | 环境 / 默认                 | `env.template` + Compose |
| `LYRAFLOCK_AI_MODEL_GATEWAY_TIMEOUT_SECONDS`   | `float` | `30.0` | > 0.0；≤ 600.0                                                                                                                                              | 秒             | 静态提供方（Ollama）的单次模型生成截止；vLLM 使用实例档位，此字段仅可保留默认值；启动与清理的每个等待阶段最多 min(配置值, 30 秒) | 环境 / 默认                 | `env.template` + Compose |
| `LYRAFLOCK_AI_MODEL_GATEWAY_TEMPERATURE`       | `float` | `0.2`  | ≥ 0.0；≤ 2.0                                                                                                                                                | 无量纲采样参数 | 静态提供方（Ollama）的采样温度；vLLM 使用实例档位，此字段仅可保留默认值                                                          | 环境 / 默认                 | `env.template` + Compose |

## Agent

| 环境变量                              | 类型  | 默认值   | 合法值与格式 | 单位       | 职责                                                               | 来源        | 容器部署                 |
|---------------------------------------|-------|----------|--------------|------------|--------------------------------------------------------------------|-------------|--------------------------|
| `LYRAFLOCK_AI_TASK_TIMEOUT_SECONDS`   | `int` | `3600`   | ≥ 1          | 秒         | 每个新执行轮的绝对时限，包含排队；重启和自动恢复沿用该轮受理值     | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_TASK_MODEL_CALL_LIMIT`  | `int` | `96`     | ≥ 1          | 次         | 每轮根任务及全部子任务共享的模型调用额度                           | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_TASK_TOOL_CALL_LIMIT`   | `int` | `192`    | ≥ 1          | 次         | 每轮根任务及全部子任务共享的工具派发额度，恢复时重新派发也计数     | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_TASK_DELEGATION_LIMIT`  | `int` | `4`      | ≥ 0          | 个         | 每轮根任务可创建的只读子任务总额度                                 | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_TASK_DELEGATION_DEPTH`  | `int` | `2`      | ≥ 0；≤ 2     | 层         | 允许的委派深度，最多两层                                           | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_TASK_ACTIVE_CHILDREN`   | `int` | `2`      | ≥ 1；≤ 2     | 个         | 同一根任务最多同时执行两个只读子任务；模型调用另受共享资源容量约束 | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_TASK_INPUT_LIMIT_BYTES` | `int` | `262144` | ≥ 1          | UTF-8 字节 | 完整模型请求的输入容量，包含工具定义和私有续接                     | 环境 / 默认 | `env.template` + Compose |

## Audit

| 环境变量                                       | 类型  | 默认值   | 合法值与格式       | 单位 | 职责                                                        | 来源        | 容器部署                 |
|------------------------------------------------|-------|----------|--------------------|------|-------------------------------------------------------------|-------------|--------------------------|
| `LYRAFLOCK_AI_AUDIT_RETENTION_SECONDS`         | `int` | `604800` | ≥ 604800；≤ 604800 | 秒   | 业务写操作脱敏审计固定保留 7 天                             | 环境 / 默认 | `env.template` + Compose |
| `LYRAFLOCK_AI_MANAGED_ARTIFACT_RETENTION_DAYS` | `int` | `7`      | ≥ 1；≤ 7           | 天   | 运行时临时制品与 Recognition 自动验证报告的统一保留上限天数 | 环境 / 默认 | `env.template` + Compose |

## 跨边界投影与激活闭包

每个投影字段在所属命名空间内有一个激活角色。只有 `trigger` 能启用集成，`dependent` 只在启用时允许填写实现目标。`baseline` 提供非空的安全默认值，`inert` 保存凭证文件引用，两者均不会启用集成。Settings 按表中的策略规范化取值、校验实现引用并约束本地路径。

| 环境变量                                      | 投影命名空间  | 目标字段           | 来源              | activation 角色 | 启用时必填 | 值规范化                 | 引用类型         | 路径策略              |
|-----------------------------------------------|---------------|--------------------|-------------------|-----------------|------------|--------------------------|------------------|-----------------------|
| `LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_REF`     | `model_daily` | `provider_ref`     | `direct`          | `trigger`       | 否         | `strip_text`             | `model_provider` | `none`                |
| `LYRAFLOCK_AI_MODEL_GATEWAY_CREDENTIAL_FILE`  | `model_daily` | `credential`       | `credential_file` | `inert`         | 否         | `strip_text`             | `none`           | `optional_local_file` |
| `LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_OPTIONS` | `model_daily` | `provider_options` | `direct`          | `dependent`     | 否         | `implementation_options` | `none`           | `none`                |
| `LYRAFLOCK_AI_MODEL_GATEWAY_TIMEOUT_SECONDS`  | `model_daily` | `timeout_seconds`  | `direct`          | `baseline`      | 否         | `none`                   | `none`           | `none`                |
| `LYRAFLOCK_AI_MODEL_GATEWAY_TEMPERATURE`      | `model_daily` | `temperature`      | `direct`          | `baseline`      | 否         | `none`                   | `none`           | `none`                |

## 容器部署暴露例外

下表列出 Compose 固定设置、共享配置和 Secret 挂载所用的字段，以及容器部署不开放的运行时专用字段。

| 环境变量                                         | 暴露方式         | 原因                                                                                |
|--------------------------------------------------|------------------|-------------------------------------------------------------------------------------|
| `LYRAFLOCK_AI_BIND_HOST`                         | Compose 受管注入 | 容器后端固定监听 Compose 私网接口，宿主操作员不得改成另一监听边界                   |
| `LYRAFLOCK_AI_PORT`                              | Compose 受管注入 | 容器后端端口由 Compose 网络和健康检查共同固定，宿主只配置网关公开端口               |
| `LYRAFLOCK_AI_DEPLOY_PLATFORM`                   | Compose 受管注入 | 部署平台标签由 Compose 组合根固定，不能由实例环境模板伪造                           |
| `LYRAFLOCK_AI_DEPLOY_PROFILE`                    | Compose 受管注入 | 部署配置标签只接受 Compose 组合根指定的值                                           |
| `LYRAFLOCK_AI_LOG_LEVEL`                         | 容器不暴露       | 当前容器部署固定使用应用默认日志级别，未开放实例级动态覆盖入口                      |
| `LYRAFLOCK_AI_APP_NAME`                          | 容器不暴露       | 应用名称随制品发布，当前容器实例不提供重命名入口                                    |
| `LYRAFLOCK_AI_APP_VERSION`                       | 容器不暴露       | 应用版本随制品发布，不能由实例环境模板覆盖为不真实版本                              |
| `LYRAFLOCK_AI_SERVICE_CODE`                      | 容器不暴露       | 服务标识随制品发布，当前容器实例不提供别名入口                                      |
| `LYRAFLOCK_AI_BUILD_COMMIT`                      | Compose 受管注入 | 构建提交号只从 Compose 构建参数镜像，避免实例配置伪造制品来源                       |
| `LYRAFLOCK_AI_BUILD_TIME`                        | Compose 受管注入 | 构建时间只从 Compose 构建参数镜像，避免实例配置伪造制品来源                         |
| `LYRAFLOCK_AI_RELOAD`                            | 容器不暴露       | 容器部署禁止内置热重载，进程更新只能通过受控容器重启完成                            |
| `LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE`         | Compose 受管注入 | 正式容器只读挂载插件配置目录，宿主路径由实例 Profile 独立登记                       |
| `LYRAFLOCK_AI_CONVERSATION_POSTGRES_SECRET_FILE` | Compose 受管注入 | 应用数据库的会话任务职责角色与实例身份由可信安装配置绑定                            |
| `LYRAFLOCK_AI_WB_IDENTITY_POSTGRES_SECRET_FILE`  | Compose 受管注入 | 应用数据库的账户和组织职责角色与实例身份由可信安装配置绑定                          |
| `LYRAFLOCK_AI_WB_UPLOAD_POSTGRES_SECRET_FILE`    | Compose 受管注入 | 应用数据库的附件与上传职责角色与实例身份由可信安装配置绑定                          |
| `LYRAFLOCK_AI_WB_OCR_POSTGRES_SECRET_FILE`       | Compose 受管注入 | 应用数据库的文字识别职责角色与实例身份由可信安装配置绑定                            |
| `LYRAFLOCK_AI_STORAGE_GENERATION`                | Compose 受管注入 | 应用数据库逻辑代次由部署 plan 与物理实例绑定，Profile 不得手工选择                  |
| `LYRAFLOCK_AI_STORAGE_BACKUP_KEY_FILE`           | Compose 受管注入 | 备份密钥路径由 Compose Secret 挂载点固定，env.template 只保存宿主 Secret 文件路径   |
| `LYRAFLOCK_AI_MODEL_GATEWAY_CREDENTIAL_FILE`     | Compose 受管注入 | 模型 provider 凭证路径由 Compose Secret 挂载点固定，env.template 只保存宿主文件路径 |

## 来源与优先级

Settings 按配置类别选择输入来源。网关认证、模型提供方凭证和备份密钥另由相应组件校验。

| 配置类别     | 当前字段允许来源 | 缺失与冲突处理                                         |
|--------------|------------------|--------------------------------------------------------|
| 普通值       | 环境 / 默认      | 字段未提供且声明默认值时使用默认；必填值缺失则启动失败 |
| 私密文件路径 | 环境 / 默认      | 环境值只承载路径；字段未提供且声明默认值时使用默认路径 |

JSON、`.env` 直读、本地 runtime override 和任何未登记别名均不是应用配置来源。Compose 可以读取部署 `.env`，但只把规范环境变量与 Secret 文件挂载传给进程。

## Settings 可执行组合不变量

Settings 启动时按下表检查字段组合。材料、模型提供方、适配器、就绪状态与 Scope 子集的跨组件校验见[治理控制与验证矩阵](control_verification_matrix.md)。

| 规则引用                          | 规则域         | 参与字段                                                                                                                                                                                                                                                             | 约束                                                                                             |
|-----------------------------------|----------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|--------------------------------------------------------------------------------------------------|
| `pagination_windows`              | 分页窗口       | `LYRAFLOCK_AI_CONVERSATION_LIST_DEFAULT_LIMIT`、`LYRAFLOCK_AI_CONVERSATION_LIST_MAX_LIMIT`、`LYRAFLOCK_AI_CONVERSATION_DETAIL_DEFAULT_MESSAGE_LIMIT`、`LYRAFLOCK_AI_CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT`                                                           | 列表、详情消息与事件的默认窗口均不得超过各自最大窗口。                                           |
| `message_rate_and_concurrency`    | 消息频率与并发 | `LYRAFLOCK_AI_MESSAGE_ACCOUNT_RATE_LIMIT_PER_MINUTE`、`LYRAFLOCK_AI_MESSAGE_CONVERSATION_RATE_LIMIT_PER_MINUTE`、`LYRAFLOCK_AI_MESSAGE_CONVERSATION_CONCURRENCY_LIMIT`                                                                                               | 单账号分钟限额不得小于单会话分钟限额；单会话并发固定为 1。                                       |
| `message_lease_order`             | 消息租约       | `LYRAFLOCK_AI_MESSAGE_LEASE_HEARTBEAT_SECONDS`、`LYRAFLOCK_AI_MESSAGE_CONCURRENCY_LEASE_SECONDS`、`LYRAFLOCK_AI_MESSAGE_IDEMPOTENCY_IN_PROGRESS_TTL_SECONDS`、`LYRAFLOCK_AI_MESSAGE_EXECUTION_DEADLINE_SECONDS`                                                      | 心跳必须小于租约一半；in-progress TTL 必须大于租约；请求截止必须小于租约。                       |
| `storage_capacity_watermarks`     | 存储水位       | `LYRAFLOCK_AI_STORAGE_WARNING_RATIO`、`LYRAFLOCK_AI_STORAGE_BLOCK_RATIO`、`LYRAFLOCK_AI_STORAGE_DISK_WARNING_FREE_BYTES`、`LYRAFLOCK_AI_STORAGE_DISK_BLOCK_FREE_BYTES`、`LYRAFLOCK_AI_STORAGE_DISK_WARNING_FREE_RATIO`、`LYRAFLOCK_AI_STORAGE_DISK_BLOCK_FREE_RATIO` | 逻辑 warning 必须低于 block；磁盘剩余字节与比例的 warning 必须比 block 更宽松。                  |
| `single_snapshot_reload`          | 热重载         | `LYRAFLOCK_AI_RELOAD`                                                                                                                                                                                                                                                | reload 固定为 false；源码变更通过外部进程重启并重新冻结配置。                                    |
| `optional_integration_activation` | 可选集成启停   | `LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_REF`、`LYRAFLOCK_AI_MODEL_GATEWAY_CREDENTIAL_FILE`、`LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_OPTIONS`、`LYRAFLOCK_AI_MODEL_GATEWAY_TIMEOUT_SECONDS`、`LYRAFLOCK_AI_MODEL_GATEWAY_TEMPERATURE`                                       | 每个投影命名空间恰有一个 trigger；关闭时不得残留 dependent，启用时 required dependent 必须非空。 |

## 残余风险

- Caddy 终止工作台 HTTPS。到应用的 HTTP 仅存在于隔离的容器网络内。
- 正式部署显式登记每个允许访问的客户端 IPv4 `/32`，并在宿主核实 ACL、证书和服务状态。
- PostgreSQL 按实例隔离，当前单机部署尚未提供数据库自动故障转移。

## 关联运维材料

- 边缘 TLS、ACL、systemd 与 PKI 的独立机器策略：
  [`runtime-policy.json`](../../deploy/runtime-policy.json)；操作说明：
  [`edge_security/README.md`](../../deploy/edge_security/README.md)。
- 容器实际映射、Secret 挂载与启动验收：[`deploy/OPERATIONS.md`](../../deploy/OPERATIONS.md)。
- 当前 Schema、应用数据库 generation、备份与失败恢复边界：
  [`storage_generation_operations.md`](storage_generation_operations.md)。
- readiness 原因码与公开错误：[`readiness_and_errors.md`](readiness_and_errors.md)。
- 边缘安全环境证据、外部依赖与单机数据库风险：[`residual_risks.md`](residual_risks.md)。
