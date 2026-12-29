# 宿主运行控制

本包确认宿主机账号和 Linux 进程是否属于指定容器，按限制执行 Docker 命令，并为不同进程分配可用的资源槽位。
调用方指定容器标签规则、任务范围和业务成功条件。运行控制层按这些要求检查容器从启动到退出的状态，并使用完整容器 ID 验证 Linux 对端进程的归属。

账号调用方提供期望身份，核心进行名称与 UID 的双向核对。首次安装允许账号及 UID 同时尚未被占用。
Docker 调用方提供执行规格，指定标签前缀时才应用相应策略。账号创建和业务配置读取由调用方负责。安装入口将身份核对错误转换为安装错误。

容量调用方绑定稳定资源引用与只读容量清单，内核 `flock` 为每个槽位提供跨进程独占。容量 1 复用原单锁文件；
容量大于 1 使用版本化清单与稳定槽位文件。部署以 root 首装，更新验证并复用原 inode；配置不一致、清单或
槽位漂移均拒绝使用。运行进程只使用已有文件。调整容量前须排空调用，再迁移绑定。
等待槽位计入调用者的原预算。等待超时、关闭或取消时停止派发，已启动的子任务持有许可直至清理完成。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- [\_\_init\_\_.py](__init__.py) — 通用宿主身份、Docker 容器生命周期与 Linux 容器身份机制；业务层负责政策和解释。
- [capacity.py](capacity.py) — 使用调用方提供的配置和预置槽位文件，通过内核锁限制跨进程资源容量。
- [container\_identity.py](container_identity.py) — 验证完整 Docker 容器 ID 与 Linux cgroup 记录中的容器身份。
- [docker.py](docker.py) — 提供本机 Docker 命令、容器规格与精确生命周期回读控制。
- [identity.py](identity.py) — 核对既有宿主账号的名称和数值身份，账号安装与业务配置由调用方管理。
- [model\_switch.py](model_switch.py) — 业务受理事务和本机部署控制器共用的模型用途锁与停止标记。
- [resource\_files.py](resource_files.py) — 发布无秘密内容的稳定资源锁文件；部署提供目录，更新只验证并复用原 inode。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
