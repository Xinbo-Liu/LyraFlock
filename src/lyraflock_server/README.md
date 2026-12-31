# 工作台服务入口

本包随 LyraFlock 的 wheel 一起安装，负责创建 Web 应用、管理进程的启动与关闭，并连接模型和存储适配器。工作台和管理页面共用一个 HTTPS 地址。浏览器调用的接口由 [business_workbench](../business_workbench/README.md) 提供，前端页面在 [frontend](../../frontend/) 中构建。

## 入口与资源归属

- [组合入口](combined_application.py)创建并管理应用运行所需的资源，再将站点交给[工作台 HTTP 应用](workbench_http.py)。[分派策略](origin_dispatch.py)要求请求的主机名和路径都匹配。页面在根路径后使用 URL 片段导航，因此直接刷新某个页面时，服务端收到的路径仍是 `/`。未登记的接口或路径会返回错误。
- [回环探针](health.py)区分 `/healthz` 进程存活与 `/readyz` 服务就绪。只接受同一网络命名空间的本机直接 GET，主机名必须与监听端口对应。不要经公开代理转发探针。
- [角色端口](oci/ports.py)与[容器入口](oci/web.py)读取安装阶段生成的只读配置和角色套接字，并持有实例运行租约。`python -m lyraflock_server` 需要已经装配的运行环境。只有 Python 包和网页资源时请先按[安装指南](../../deploy/workbench_host/README.md#安装与日常使用)准备实例。
- 工作台账号、任务、上传、OCR 与知识资料有独立的存储和访问边界。受理时记录责任主体，执行和交付前按当前权限复核。停用、撤权或资料删除后的旧结果也须重新核验。
- [部署与维护](../../deploy/README.md)管理系统账户、安装记录、网关、依赖、凭据与服务。同版恢复需要配套的应用、配置、存储与知识索引，详见[全新安装与同版本恢复](../../deploy/OPERATIONS.md#全新安装与同版本恢复)。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[native/](native)**
  - [\_\_init\_\_.py](native/__init__.py) — 原生 Linux 工作台入口与受限宿主服务客户端。
  - [\_\_main\_\_.py](native/__main__.py) — 先解析无状态命令，再按动作加载工作台实例或本机账号管理资源。
  - [application\_database.py](native/application_database.py) — 供原生工作台与账号命令使用的运行角色数据库。
  - [async\_process.py](native/async_process.py) — 工作台子进程的创建、管道与回收归属；请求取消不能遗弃已经创建的进程。
  - [diagnostic\_reader.py](native/diagnostic_reader.py) — 将已认证内部账户的诊断查询交给固定宿主读取器，页面不持有 journal 或宿主管理权限。
  - [import\_preparation\_client.py](native/import_preparation_client.py) — 原生部署的上传准备客户端，按已登记的实例交接原上传引用。
  - [material\_reader.py](native/material_reader.py) — 通过固定宿主读取程序获取有界预览和切片、流式读取原文件，网页进程不持有 CAS 访问权限。
  - [operation\_runtime.py](native/operation_runtime.py) — 固定宿主入口的动作编码、进程生命周期与运行观察。
  - [runtime\_lease.py](native/runtime_lease.py) — 工作台 Web、账户命令与宿主准备操作共用安装目录中的唯一停写锁。
  - [workbench\_ports.py](native/workbench_ports.py) — 从原生安装清单装配工作台的平台端口，固定每个辅助程序的实例归属。
- **[oci/](oci)**
  - [\_\_init\_\_.py](oci/__init__.py) — 工作台 OCI 运行角色和实例内端口。
  - [bootstrap.py](oci/bootstrap.py) — 在 OCI 实例的维护租约内准备模型或按安装方交付的口令初始化管理员。
  - [diagnostic\_collector.py](oci/diagnostic_collector.py) — 从本机 OCI 引擎读取登记实例的容器状态和日志，只向临时索引写入安全投影。
  - [diagnostic\_index.py](oci/diagnostic_index.py) — 查询实例的临时安全事件索引。索引代次、查询窗口和筛选身份共同约束续页。
  - [diagnostics.py](oci/diagnostics.py) — OCI 运行诊断端口。宿主采集进程没有请求入口，查询进程降权后只读实例索引。
  - [erasure.py](oci/erasure.py) — 在受信操作执行器中维护本实例的工作台数据库和文件，业务及证据工作器不接触维护凭据。
  - [imports.py](oci/imports.py) — 工作台上传发布接收端。单次进程只读取上传域，只在本实例的导入箱发布已封存资料。
  - [materials.py](oci/materials.py) — 通过实例私有端口交付已按空间授权的原件和材料。
  - [model\_verification.py](oci/model_verification.py) — 在工作台自身的网络与职责凭据下核验模型协议和受影响的已受理任务。
  - [operations.py](oci/operations.py) — 以原操作号接续本实例资料任务。接收回执和数据库业务结果各自保有自己的身份。
  - [ports.py](oci/ports.py) — 工作台 Web 进程只通过实例内的角色套接字读取日志、交接资料和接续操作。
  - [standalone.py](oci/standalone.py) — 单机容器工作台与本机健康检查入口。运行进程不接触建库凭据或 Docker 引擎。
  - [standalone\_model.py](oci/standalone_model.py) — 单机容器的只读模型候选、脱敏回执与低权限首次登记。安装进程只调用本地编译。
  - [task\_authority.py](oci/task_authority.py) — 按工作台身份读取原操作、请求和当前账号权限。只返回派发需要的有限字段。
  - [task\_executor.py](oci/task_executor.py) — 以知识库的控制命令、隔离任务和独立观察器执行本实例已受理的动作。
  - [task\_installation.py](oci/task_installation.py) — 从本实例的安装回执、离线构建记录和本机 OCI 引擎解析资料执行能力。
  - [unix\_http.py](oci/unix_http.py) — 实例内 HTTP 套接字仅接受工作台身份，每个请求在独立进程中处理。
  - [web.py](oci/web.py) — 用容器只读配置和各运行角色的套接字装配工作台 HTTP 服务。
- [\_\_init\_\_.py](__init__.py) — 装配工作台服务、任务执行器和实例运行资源。
- [\_\_main\_\_.py](__main__.py) — 从只读的实例安装记录启动同源工作台。
- [combined\_application.py](combined_application.py) — 为工作台装配同源 HTTP 接口、前端和进程级运行资源。
- [diagnostic\_query.py](diagnostic_query.py) — 运行日志查询的筛选、游标绑定和响应预算，供不同部署读取同一公开合同。
- [health.py](health.py) — 仅向同一网络命名空间的回环探针提供存活和就绪快照。
- [import\_publication.py](import_publication.py) — 核对单个上传的原字节、数据库租约及目标归属，封存为不可变导入包。
- [import\_queue.py](import_queue.py) — 推进已完成交接准备的工作台批量上传，复用原操作身份、后台单元和阶段记录。
- [local\_runtime.py](local_runtime.py) — 单机包和单机容器共享的进程诊断与运行凭据路径映射。
- [material\_reader.py](material_reader.py) — 投影已授权材料的读取请求，并核对预览、切片与评测分段的响应。
- [model\_configuration.py](model_configuration.py) — 在已选实例内执行模型配置用例；不启动模型客户端或重新加载应用服务。
- [operation\_dispatch.py](operation_dispatch.py) — 按知识控制计划唤醒和观察任务。传输只交付单个动作，不解释业务状态。
- [origin\_dispatch.py](origin_dispatch.py) — 按监听入口的 Host 和路径分派 ASGI 请求，生命周期由宿主承接。
- [path\_policy.py](path_policy.py) — 站点的精确路径与带尾斜线前缀；ASGI 分派和 Caddy 同源消费。
- [publication\_maintenance.py](publication_maintenance.py) — 在同一维护周期推进空间发布和工作台上传，适配原账户权限复核与宿主唤醒。
- [runtime\_settings.py](runtime_settings.py) — 核对工作台的运行凭据与存储代次，再从正式配置创建应用计划。
- [runtime\_storage.py](runtime_storage.py) — Web 角色的 PostgreSQL 连接池、实例绑定校验和存储生命周期。
- [standalone\_config.py](standalone_config.py) — 单机容器安装方与工作台共同核验的安装回执和 HTTPS 站点身份。
- [standalone\_model.py](standalone_model.py) — 原生工作台和单机容器共享的文本服务输入与单地址授权，编译期间不访问网络。
- [upload\_erasure.py](upload_erasure.py) — 两种工作台安装按同一治理义务清退上传表、暂存文件及导入副本。
- [workbench\_composition.py](workbench_composition.py) — 组合工作台的窄应用用例和诊断适配器；运行资源生命周期仍由统一宿主持有。
- [workbench\_http.py](workbench_http.py) — 在统一宿主中组合 HTTP 生命周期、追踪和工作台路由。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
