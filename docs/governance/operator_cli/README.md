# LyraFlock Operator CLI

手动维护实例时，使用 `lyfk` 查看中文帮助和执行结果。编写自动化脚本时，使用 `deploy/deploy.py` 读取格式固定的 JSON。两种方式共用命令处理逻辑、权限检查和执行策略。安装后，主机上的命令会绑定到目标实例。

第一次从完整源码安装工作台时，请使用单独的[工作台安装与维护命令](../../../deploy/workbench_host/README.md#安装与日常使用)。收到标准包后怎样检查文件、选择运行方式，请参阅[部署入口](../../../deploy/README.md)。

- [命令参考](command-reference.md)列出了每条命令的参数、所需权限、执行后会产生的变化、输出和示例。复制命令前，请先替换示例中标明的值。
- [部署运维手册](../../../deploy/OPERATIONS.md)介绍部署、回滚、日志、备份和支持包的操作步骤。
- [CLI 架构](architecture.md)说明命令登记、输出通道、交互和失败处理。
- [部署控制面契约](../../../deploy/GOVERNANCE.md)说明实例状态、锁、并发写入校验和事务恢复。
- [部署目录](../../../deploy/README.md)列出源码入口和实现模块。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- [architecture.md](architecture.md) — 日常运维可以用 lyfk 查看中文结果。自动化脚本应从机器接口读取规范的 JSON 输出。两者使用同一套命令定义。部署控制面负责维护实例状态和资源记录，并在中断后恢复事务。源码中的 ./lyfk instance 会单独调用工作台安装器，使用条件见宿主手册。
- [command-reference.md](command-reference.md) — LyraFlock Operator CLI 命令参考

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
