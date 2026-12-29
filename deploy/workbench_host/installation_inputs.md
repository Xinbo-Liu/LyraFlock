# 工作台首装输入示例

下面以同一个实例为例，介绍三份安装配置分别需要哪些文件、不同文件的字段如何对应，以及怎样比对校验值。

[返回安装步骤](README.md#静态预检与安装) · [主机与证书](README.md#配置与运行身份) · [同机保护清单](../OPERATIONS.md#同机实例保护清单)

展开各节即可查看完整的 JSON 示例。文件名与安装命令中的参数对应。请把路径、端口、账号、设备号、UUID、镜像地址和校验值换成实际部署使用的值。配置和密钥应保存在受管目录中，切勿提交到仓库。

## 1. 工作台配置

由管理员准备 `workbench.json`。使用编译后的[本机配置](../../docs/governance/instance-configuration.md#原生工作台安装)时，直接传入相应目录，跳过这份手写文件。

- 确定站点地址、监听地址、证书、Caddy、组织和实例标识。示例网关只监听本机，提供远程访问时需使用实际受控地址和匹配的证书。
- 为应用与网关分配独立的 UID、GID 和端口。核对数据、运行、配置及治理目录。用 `stat -c '%d %i'` 读取[应用 PostgreSQL 的数据目录](../README.md#应用-postgresql-首次安装)的设备号和 inode，依次填入 `postgres_data_device` 和 `postgres_data_inode`。
- `formal_environment_file` 和各数据库凭据路径必须在本实例 `config_root` 内。各角色分别指向自己的凭据文件。保护清单覆盖同机保留实例，即使它们已经停机。
- 先规划知识服务的独立私网、操作组、运行根和管理端口。`knowledge_instance_resources` 与下一份配置中的 `instance_resources` 使用同一对象。`postgres_admin_port` 与 `database_admin_port` 必须相等。

<details>
<summary>展开 workbench.json 示例</summary>

```json
{
  "repository_root": "/srv/lyraflock/source",
  "data_root": "/srv/lyraflock/data/studio-app",
  "formal_environment_file": "/srv/lyraflock/config/studio-app/formal.env",
  "protected_instances_file": "/srv/lyraflock/protected-instances.json",
  "knowledge_root": "/srv/lyraflock/knowledge",
  "knowledge_run_ref": "0193d344-9a10-7000-8000-000000000001",
  "knowledge_instance_resources": {
    "instance_id": "workbench",
    "network_plan": {
      "data_subnet": "172.28.241.0/24",
      "embedding_subnet": "172.28.242.0/24",
      "application_subnet": "172.28.245.0/24",
      "postgres_admin_port": 15433
    },
    "data_network": "knowledge_data",
    "embedding_network": "knowledge_embedding",
    "application_network": "knowledge_application",
    "persistent_unit_prefix": "lyraflock-workbench-kb-",
    "managed_unit_prefix": "lyraflock-kb-",
    "target_unit": "lyraflock-workbench-knowledge.target",
    "journal_namespace": "lyraflock-workbench",
    "operator_group": "lyraflock_kb_operator",
    "operator_gid": 10101,
    "runtime_root": "/opt/lyraflock-kb/instances/workbench/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "schema_version": 3
  },
  "application_instance_resources": {
    "schema_version": 1,
    "instance_id": "studio-app",
    "config_root": "/srv/lyraflock/config/studio-app",
    "runtime_root": "/srv/lyraflock/runtime/studio-app",
    "data_root": "/srv/lyraflock/data/studio-app",
    "postgres_data_root": "/srv/lyraflock/postgres/studio-app",
    "postgres_data_device": 1,
    "postgres_data_inode": 2,
    "governance_root": "/srv/lyraflock/governance/studio-app",
    "backend_uid": 12001,
    "backend_gid": 12001,
    "gateway_uid": 12002,
    "gateway_gid": 12002,
    "listen_port": 8090,
    "https_listen_port": 8443,
    "database_admin_port": 15433
  },
  "application_postgres_secrets": {
    "database_id": "studio-app-database",
    "app_core": "/srv/lyraflock/config/studio-app/postgres/app_core.json",
    "wb_identity": "/srv/lyraflock/config/studio-app/postgres/wb_identity.json",
    "wb_upload": "/srv/lyraflock/config/studio-app/postgres/wb_upload.json",
    "wb_ocr": "/srv/lyraflock/config/studio-app/postgres/wb_ocr.json",
    "ocr_reader": "/srv/lyraflock/config/studio-app/postgres/ocr_reader.json",
    "ocr_maintenance": "/srv/lyraflock/config/studio-app/postgres/ocr_maintenance.json",
    "identity_reader": "/srv/lyraflock/config/studio-app/postgres/identity_reader.json",
    "upload_reader": "/srv/lyraflock/config/studio-app/postgres/upload_reader.json",
    "upload_maintenance": "/srv/lyraflock/config/studio-app/postgres/upload_maintenance.json",
    "core_maintenance": "/srv/lyraflock/config/studio-app/postgres/core_maintenance.json"
  },
  "storage_instance_id": "studio-app",
  "storage_generation": "postgres-v1",
  "public_origin": "https://workbench.example:8443",
  "listen_port": 8090,
  "https_listen_port": 8443,
  "organization_context_ref": "studio",
  "tls_certificate": "/srv/lyraflock/site/fullchain.pem",
  "tls_private_key": "/srv/lyraflock/site/site.key",
  "https_listen_host": "127.0.0.1",
  "caddy_executable": "/usr/local/bin/caddy"
}
```

</details>

## 2. 知识服务配置

准备 `knowledge.json`。对照同一次构建和主机分配记录填写。

- `source_root`、`isolated_root` 和 `run_ref` 依次对应工作台的 `repository_root`、`knowledge_root` 和 `knowledge_run_ref`。用新 UUIDv7 标识本次运行，两个文件共用一个值。
- `source_commit` 取完整源码提交，与构建清单、知识运行根尾部和前端清单核对。`image_references` 取已核对的 Linux amd64 镜像引用，保留 `@sha256:…`。
- `project_build_manifest` 指向构建上下文上一级的 `build-input-manifest.json`。组合首装要填写 `runtime_candidate_identity`。`manifest_digest` 取该文件原始字节的 SHA-256，不能抄其中的 `record_digest`。`wheel_digest` 取同一上下文中的唯一项目 wheel 的 SHA-256。两者都加 `sha256:` 前缀。
- 下方示例为受管 GPU。按[嵌入服务选择](../../docs/governance/capabilities.md#嵌入服务选择)选择一种归属。只在本机分配 GPU 时核对 `nvidia-ctk cdi list` 和审批记录，使用实际 UUID。
- 受管 CPU 将 `embedding_gpu_uuid` 设为 `null`，用锁定的 `tei-cpu-1.9.4` 替换 GPU TEI 镜像项。两种受管模式都需要完整的 `embedding_model_root`。
- 外部 TEI 同样使用 `null`，移除本机 TEI 镜像项，并提供 `external_embedding`。本机 `embedding_model_root` 仍须包含匹配清单的分词器文件。

<details>
<summary>展开 knowledge.json 示例</summary>

```json
{
  "source_root": "/srv/lyraflock/source",
  "isolated_root": "/srv/lyraflock/knowledge",
  "run_ref": "0193d344-9a10-7000-8000-000000000001",
  "source_commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "image_references": {
    "postgresql-control-18.6": "registry.example/postgresql-control-18.6@sha256:1111111111111111111111111111111111111111111111111111111111111111",
    "qdrant-retrieval-1.20.0": "registry.example/qdrant-retrieval-1.20.0@sha256:2222222222222222222222222222222222222222222222222222222222222222",
    "tei-embedding-runtime-1.9.4": "registry.example/tei-embedding-runtime-1.9.4@sha256:3333333333333333333333333333333333333333333333333333333333333333",
    "project-service": "registry.example/project-service@sha256:4444444444444444444444444444444444444444444444444444444444444444"
  },
  "project_build_manifest": "/srv/lyraflock/build/build-input-manifest.json",
  "embedding_model_root": "/srv/lyraflock/assets/embedding",
  "embedding_gpu_uuid": "GPU-00000000-0000-0000-0000-000000000000",
  "instance_resources": {
    "instance_id": "workbench",
    "network_plan": {
      "data_subnet": "172.28.241.0/24",
      "embedding_subnet": "172.28.242.0/24",
      "application_subnet": "172.28.245.0/24",
      "postgres_admin_port": 15433
    },
    "data_network": "knowledge_data",
    "embedding_network": "knowledge_embedding",
    "application_network": "knowledge_application",
    "persistent_unit_prefix": "lyraflock-workbench-kb-",
    "managed_unit_prefix": "lyraflock-kb-",
    "target_unit": "lyraflock-workbench-knowledge.target",
    "journal_namespace": "lyraflock-workbench",
    "operator_group": "lyraflock_kb_operator",
    "operator_gid": 10101,
    "runtime_root": "/opt/lyraflock-kb/instances/workbench/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "schema_version": 3
  },
  "runtime_candidate_identity": {
    "manifest_digest": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    "wheel_digest": "sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
  },
  "protected_instances_file": "/srv/lyraflock/protected-instances.json"
}
```

</details>

## 3. 任务与查询资产

准备 `task-assets.json`。从同一提交的[离线资产](../../docs/knowledge_base/contract/specifications/delivery_and_operations.md#离线资产准备与分发)提取文件，保留[构建与验证材料](../../docs/knowledge_base/contract/specifications/delivery_and_operations.md#持久服务与任务资产)。

- `python_runtime_root` 是从已核验的 `project-service` 镜像导出的 `/usr/local`，其下直接可见 `bin/` 和 `lib/`。两个 OCI 目录分别提供项目和 Docling 镜像的完整导出。
- `project_build_context` 下有 `build-inputs/project-runtime-wheel-inventory.json` 及其中指定的唯一 wheel。`image_verification_root` 下有同一份构建清单、`project-service-image.json`、`docling-worker-image.json` 和 `docling-worker-runtime-check.json`。
- `clamav_signature_files` 列齐三份[特征库](../../docs/knowledge_base/contract/specifications/delivery_and_operations.md#clamav-特征库资产)。工作台组合首装还须提供 `query`，指向正式任务模型环境和[锁文件](../../docs/knowledge_base/contract/candidate-lock.json)中 `tzdb` 对应的时区 wheel。
- `operator_account` 是工作台后端的 Linux 账号。取应用实例标识的 ASCII 字节，计算 SHA-256，用前 16 位小写十六进制字符拼出账号。不要使用浏览器登录名。

<details>
<summary>展开 task-assets.json 示例</summary>

```json
{
  "python_runtime_root": "/srv/lyraflock/assets/python",
  "project_build_context": "/srv/lyraflock/build/context",
  "image_verification_root": "/srv/lyraflock/assets/verification",
  "project_oci_root": "/srv/lyraflock/assets/project-oci",
  "docling_oci_root": "/srv/lyraflock/assets/docling-oci",
  "operator_account": "lyraflock_7fbe09e9e0c56cff_app",
  "clamav_signature_files": {
    "bytecode.cvd": "/srv/lyraflock/assets/signatures/bytecode.cvd",
    "daily.cvd": "/srv/lyraflock/assets/signatures/daily.cvd",
    "main.cvd": "/srv/lyraflock/assets/signatures/main.cvd"
  },
  "query": {
    "task_model_environment": "/srv/lyraflock/config/studio-app/formal.env",
    "timezone_wheel": "/srv/lyraflock/assets/tzdata-2026.6-py2.py3-none-any.whl"
  }
}
```

</details>

## 4. 交叉核对

在 Linux 上按实际路径替换下列变量。示例命令只读文件，输出后端账号名、清单摘要和项目 wheel 摘要。确认清单内登记的文件名与实际唯一 wheel 一致。最后一条命令无输出且退出码为 0 时，两份清单的内容一致。

```sh
instance=studio-app
build=/srv/lyraflock/build
verification=/srv/lyraflock/assets/verification
printf 'lyraflock_%s_app\n' "$(printf '%s' "$instance" | sha256sum | cut -c1-16)"
sha256sum "$build/build-input-manifest.json" "$build"/context/build-inputs/project-runtime-wheel/lyraflock-*.whl
cmp "$build/build-input-manifest.json" "$verification/build-input-manifest.json"
```

再备齐同一提交的前端目录，按[静态预检与安装](README.md#静态预检与安装)进行组合检查。仅能解析 JSON 还无法证明文件真实存在、权限正确或实例可运行。
