<a id="应用-postgresql-首装合同"></a>

# 首次安装应用 PostgreSQL 的要求

安装生产实例、候选实例或工作台实例使用的应用 PostgreSQL 时，都调用 `scripts.operations.runtime.application_postgres_install`。
这个安装程序负责创建全新的集群，按职责分别创建数据库角色，并登记受管实例。准备和发布 Schema 时，请使用
`scripts.operations.storage_generation`。知识库使用的数据库由知识库安装器单独管理。

新集群把已登记的 PGDATA 直接挂载到指定镜像的卷根目录 `/var/lib/postgresql`，以免容器为上级目录创建匿名卷。
首次安装必须使用独立的空目录，不得接管已有数据或容器。

## 版本与职责

首装请求为 `lyraflockApplicationPostgresInstall/v2`，输出绑定为 `lyraflockApplicationPostgres/v2`；
不接受 v1，也不迁移或接管旧数据库。代次绑定保持 `lyraflockPostgresGeneration/v2`。
`application.deployment_kind` 必填，候选和正式应用均为 `production`，工作台为 `workbench`。

| 项目                      | production                                                                                                                                                                                            | workbench                               |
|---------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|-----------------------------------------|
| 实例根 `instance_root`    | 当前 plan 指定的应用实例根                                                                                                                                                                            | 工作台 `config_root`                    |
| 角色闭集                  | `app_core`、`wb_identity`、`wb_upload`、`wb_ocr`、`migration`、`backup`、`core_maintenance`、`core_reader`、`identity_reader`、`upload_reader`、`ocr_reader`、`upload_maintenance`、`ocr_maintenance` | 与生产实例相同，凭据和存储按实例分开    |
| 运行 UID/GID              | 中央部署合同的 10001/10001                                                                                                                                                                            | 工作台资源合同的 backend UID/GID        |
| `state_root`              | `instance_root/.local_state`                                                                                                                                                                          | 工作台独立 `data_root`                  |
| `upload_root`             | `null`                                                                                                                                                                                                | `state_root/uploads`                    |
| 控制材料                  | `instance_root/.local_control`，root 私密                                                                                                                                                             | `config_root/.local_control`，root 私密 |
| `maintenance`、`capacity` | 必填生产维护配置及采样资产                                                                                                                                                                            | 必须为 `null`，由既有工作台安装器管理   |

角色定义唯一来源为 `agent_contracts.deployment.postgres_roles.application_role_contracts`。
每条新连接按用途核验角色属性；运行、只读和备份身份不得加入其他角色，无论成员关系是否允许继承或切换。
维护角色由安装器授予 `pg_checkpoint` 成员资格。
全部 Schema 域从该声明派生，包含由迁移和备份角色使用的 `app_ops`。存储代次入口通过同一
`application_schema_bundles` 装配安装所需的各域 DDL、版本与指纹，结构登记和原生说明同步在同一事务完成。
生产不能接受额外的工作台角色。备份关闭时 `backup`、`application.backup_binding` 必须同时为 `null`；
角色闭集仍包含独立 `backup` 角色，但不会生成备份目的、复制 HBA 或备份调度。

## 首装输入

安装器读取 `instance_root/.local_control/application-postgres-install.json`，要求属主 root:root、权限 `0600`。下例展示工作台的字段结构。填写请求时，从该实例实际资源、冻结源码和供应链合同取得路径、inode、UID、SHA 和镜像。遇到未声明的 JSON 字段，安装器拒绝请求。

```json
{
  "format": "lyraflockApplicationPostgresInstall/v2",
  "instance_root": "/etc/lyraflock/instances/example-workbench",
  "application": {
    "instance_id": "example-workbench",
    "database_id": "database_example_workbench",
    "storage_generation": "generation_example_workbench",
    "deployment_kind": "workbench",
    "runtime_uid": 10411,
    "runtime_gid": 10411,
    "python_executable": "/opt/lyraflock/source/.venv/bin/python",
    "code_root": "/opt/lyraflock/source",
    "generation_binding": "/etc/lyraflock/instances/example-workbench/.local_control/generation.json",
    "backup_binding": null,
    "profiles": {
      "app_core": "/etc/lyraflock/instances/example-workbench/postgres-runtime/app_core.json",
      "wb_identity": "/etc/lyraflock/instances/example-workbench/postgres-runtime/wb_identity.json",
      "wb_upload": "/etc/lyraflock/instances/example-workbench/postgres-runtime/wb_upload.json",
      "wb_ocr": "/etc/lyraflock/instances/example-workbench/postgres-runtime/wb_ocr.json",
      "migration": "/etc/lyraflock/instances/example-workbench/.local_control/profiles/migration.json",
      "backup": "/etc/lyraflock/instances/example-workbench/.local_control/profiles/backup.json",
      "core_maintenance": "/etc/lyraflock/instances/example-workbench/.local_control/profiles/core_maintenance.json",
      "core_reader": "/etc/lyraflock/instances/example-workbench/.local_control/profiles/core_reader.json",
      "identity_reader": "/etc/lyraflock/instances/example-workbench/.local_control/profiles/identity_reader.json",
      "upload_reader": "/etc/lyraflock/instances/example-workbench/.local_control/profiles/upload_reader.json",
      "upload_maintenance": "/etc/lyraflock/instances/example-workbench/.local_control/profiles/upload_maintenance.json",
      "ocr_reader": "/etc/lyraflock/instances/example-workbench/.local_control/profiles/ocr_reader.json",
      "ocr_maintenance": "/etc/lyraflock/instances/example-workbench/.local_control/profiles/ocr_maintenance.json"
    },
    "pgdata": "/data/lyraflock/postgres/example-workbench/pgdata",
    "pgdata_device": 1,
    "pgdata_inode": 2,
    "state_root": "/data/lyraflock/instances/example-workbench/application",
    "upload_root": "/data/lyraflock/instances/example-workbench/application/uploads",
    "postgres_image": "从 APPLICATION_POSTGRES_IMAGE 读取锁定的完整引用",
    "postgres_port": 25435,
    "postgres_bind_address": "127.0.0.1",
    "container_name": "example-workbench-application-postgres",
    "cluster_password_file": "/etc/lyraflock/instances/example-workbench/.local_control/cluster-password",
    "application_maintenance_binding": null,
    "application_maintenance_helper": null
  },
  "resources_manifest": "/etc/lyraflock/instances/example-workbench/.local_control/resources.json",
  "resources": {
    "instance_id": "example-workbench",
    "containers": ["example-workbench-application-postgres"]
  },
  "connection": {
    "database_name": "lyraflock_example_workbench",
    "host": "localhost",
    "hostaddr": "127.0.0.1",
    "port": 25435,
    "sslmode": "disable",
    "sslrootcert": ""
  },
  "governance": {
    "deletion_ledger": "/data/lyraflock/instances/example-workbench/application/.local_backups/deletion-tombstones.aesgcm",
    "revocation_ledger": "/data/lyraflock/governance/example-workbench/revocations.json",
    "key_file": "/data/lyraflock/governance/example-workbench/governance.key"
  },
  "backup": null,
  "maintenance": null,
  "capacity": null,
  "operation_lock": "/data/lyraflock/governance/example-workbench/operation.lock",
  "operation_lock_gid": 10411,
  "postgres_project_name": "example-workbench-application-postgres",
  "docker_executable": "/usr/bin/docker",
  "protected_instances_file": "/etc/lyraflock/instances/example-workbench/protected-instances.json",
  "protected_instances_sha256": "保护清单原文的64位SHA256"
}
```

`application` 取 `ApplicationPostgresBinding` 字段，排除输出专用的 `path`、`digest`、
`application_maintenance_binding_sha256`、`application_maintenance_helper_sha256`。
镜像从 `APPLICATION_POSTGRES_IMAGE` 读取；删除账本路径从 `STORAGE_TOMBSTONE_LEDGER_PATH` 派生。
生产请求另填完整 `ApplicationPostgresMaintenanceConfigurationV1`；`capacity` 字段为
`binding_file`、`helper_file`、`service_file`、`timer_file` 四个绝对路径。
生产维护程序使用登记的 `code_root` 完整源码；该根须保留
`docs/knowledge_base/contract/candidate-lock.json`，并声明支持当前容器应用绑定版本。
首装命令生成与既有生产绑定读取均核对该声明，版本配套及恢复边界见
[应用绑定与更新](../docs/knowledge_base/contract/specifications/delivery_and_operations.md#应用绑定与更新)。

生产维护代理在执行失败时返回 2；已形成结果的序列化、写入或刷新失败返回 3，并报告
`APPLICATION_POSTGRES_MAINTENANCE_RESULT_EMISSION_FAILED`。结果传递失败不撤销已提交的清理；
调用方拒绝该次不完整响应，后续必须沿原任务身份核对和恢复，不自动重发清理请求。

## 目录与执行顺序

本次直接写入文件及运行锁的父目录须预先建立并由 root 保护；PGDATA 必须为空且 device/inode 与请求一致。
生产删除账本使用运行卷声明的目录身份。工作台状态根及其
`state`、`uploads`、`.local_backups` 三个空子目录初始均为 root:root `0700`；首装成功后才交付 backend
UID/GID。运行 Secret 和管理 Secret 必须使用不同父目录；运行父目录初始为空且为 root:root `0700`，
发布后保留 root 所有权并仅开放穿越权限。所有控制材料、角色管理文件和治理密钥源始终由 root 独占。

首个外部命令和文件写入前，安装器按冻结保护清单摘要检查 PGDATA、状态根、配置根、所有输出路径、治理资源和 PG
宿主端口，并拒绝待创建文件、运行锁及删除／撤销账本之间的路径复用。待创建文件和账本必须不存在；
既有运行锁仅在普通单链接、root 所有、组与声明一致、权限为 `0640` 且内容为空时复用。
已存在的容器、非空 PGDATA、权限或身份不符均失败，不覆盖、不自动接管。
中断保留该次已创建资源和凭据供对账，不自动回滚或盲重试。

源码维护命令由 `scripts.common.python_layout.repository_python_module_command` 读取登记根的
`pyproject.toml`，按布局声明生成隔离导入根；生产排除开发角色，工作台包含其所需角色源码。
固定维护助手与容量采样器在安装时使用同一布局派生生产导入根，不加入开发角色目录；工作台安装器
可为采样器显式提供已核验的角色源码根。两类固定入口均隔离 Python 环境并禁止生成字节码。
安装模块接收 `--configuration` 和 `--expected-digest`，随后用 `load_application_postgres_binding`
回读登记；工作台必须显式指定 `expected_deployment_kind="workbench"`。代次操作由
`managed_generation_command` 产生：全新实例先 `prepare-empty --expected-revision 0`，再把返回回执中的
revision 传给 `promote --expected-revision`。中断后先读取同一 binding 的 `status`：`preparing` 使用原
binding、插件输入及当前 revision 续作 `prepare-empty`；`prepared` 和 `publishing` 使用当前 revision
继续 `promote`，其中 `publishing` 按原发布回执对账；`active` 不再发布。
工作台正式安装预检会核对这份资源绑定的实例、数据库、代次、卷及各应用职责 Secret。
工作台安装入口独立核验源码与 wheel 身份。执行已登记的存储命令前，须确认对应源码和解释器仍存在且受 root 保护。

正式与候选分别采用同一计划的 `production_storage` 和 `candidate` 身份；两者数据库、端口、PGDATA、
控制材料及随机凭据均独立。工作台使用其资源合同，不能套用生产或候选身份。

可复现的 Linux 全流程验收见
[首装集成测试](../tests/integration/storage/test_application_postgres_installation.py)。
只有显式提供测试端口才会创建隔离集群；测试按本次标签和捕获的容器 ID 清理，不扫描或删除其他实例。
