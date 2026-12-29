# 宿主文件系统机制

本包提供通用的文件系统操作，包括确认文件身份、限制可访问的路径、确保持久保存目录项，以及对指定文件执行操作。这些功能不依赖具体的业务模块。
使用时，请从负责该项操作的模块直接导入公开接口。

`path_safety` 以显式绝对路径和消费方指定的应用根、业务子树为输入，执行词法规范化和重定向组件检查。创建目录时先限定根边界，创建后再次核对重定向。

`same_file_snapshot_v1` 只比较普通元数据快照；`same_single_link_regular_file_v1`
还要求单链接普通文件。`file_identity` 按消费方指定的 UID、GID 和模式验证文件。
Linux 权限写入使用 `set_posix_access_permissions_v1`。它通过已打开的描述符修正模式和访问 ACL，权限已匹配时保留 ctime。
`trusted_posix_path` 对生产路径要求 root:root、祖先目录不可由组或其他用户写入，并核对单链接文件及读前后的名字绑定。
显式批准的隔离根允许以 root:root 1777 的 `/tmp` 为直接父目录，根内继续遵守原有文件和目录规则。
调用方负责读取运行配置和管理业务资源。

`directory_lock.locked_directory` 锁定 Linux 目录描述符。节点状态读取使用共享锁，安装、发布与恢复取得排他锁，退出时释放。

`managed_file.replace_file` 校验已有目标的属主、权限和单链接身份。写入新内容后同步文件及父目录，已有文件内容相同时保留原 inode 并再次同步父目录。POSIX 目录同步失败会向调用方报错，重试同一内容可重新确认目录项。

权限元数据策略与真实目录绑定由 [文件系统测试](../../tests/unit/filesystem) 验证；消费方测试覆盖自身调用及业务边界。
生产 wheel 与角色脚本使用 `pyproject.toml` 中的唯一布局声明定位本包。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- [\_\_init\_\_.py](__init__.py) — 宿主文件的稳定身份、受控路径、目录项耐久化和精确操作。
- [anchored\_open.py](anchored_open.py) — 在可信目录句柄下逐级打开文件，每一步固定目录身份并拒绝符号链接。
- [compute\_isolation.py](compute_isolation.py) — 在 Linux 子进程装入所需模块后，仅允许内存计算与既有文件描述符 I/O。
- [directory\_lock.py](directory_lock.py) — 在 Linux 目录描述符上持有共享或排他锁。
- [durability.py](durability.py) — 提供受控目录项变更的跨平台耐久化原语。
- [file\_identity.py](file_identity.py) — 宿主文件的稳定身份、绝对路径和精确普通文件操作；调用方选择权限与路径策略。
- [managed\_file.py](managed_file.py) — 在宿主管理的目录中原子替换已验证属主和权限的配置文件。
- [model\_projection.py](model_projection.py) — 读取受管模型投影，生成、核对和撤销绑定配置摘要与目录内容的发布证明。
- [path\_safety.py](path_safety.py) — 提供本地绝对路径规范化、目录边界与重定向组件检查。
- [trusted\_posix\_path.py](trusted_posix_path.py) — 从根目录逐层绑定固定 Linux 路径，并核对文件读取前后的名字与元数据。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
