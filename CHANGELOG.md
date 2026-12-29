# 更新日志

这里介绍各版本的主要变化、安装方式和使用限制。查看当前源码对应的应用版本，请参阅[版本信息](release/current.json)。

## v1.0.0（计划中，尚未发布）

首个正式版本计划提供完整源码和适用于 Linux amd64 的单机离线安装包。

- **智能体管理**　个人用户可以[创建和试用智能体](docs/getting_started.md#创建自己的智能体)。组织管理员和平台管理员可以发布共享版本。发布新版后，系统此前接收的任务仍使用原版本。
- **执行与协作**　你可以让智能体独立完成任务，随时[查看进度或补充信息](docs/getting_started.md#查看任务与补充信息)，也可以让多个智能体[按步骤协作](docs/getting_started.md#让多个智能体协作)。协作时可以手动安排分工，也可以由系统拟定计划。某一步有变化时，可以只重做受影响的部分。
- **可选功能**　根据团队需要启用[文档与图片处理](docs/examples/README.md)、团队知识库和 [MCP 工具](docs/plugins/mcp-operations.md)。具体能用哪些功能，取决于部署方式、已接入的服务和用户权限。
- **自行托管**　[单机包](deploy/quickstart.md)包含工作台、Python 和 PostgreSQL。安装和登录无需本机配备 GPU。模型权重和推理服务需自行准备。团队部署前，请先了解各项功能的[服务条件](docs/governance/capabilities.md)。

首装使用空环境。单机备份只恢复到[同一构建的独立空目标](deploy/quickstart.md#停机备份和同版恢复)。本次计划不包含从预发布版升级、跨版本恢复或镜像分发。

[源码制包](docs/development/workbench_package.md) · [项目许可](LICENSE) · [第三方说明](THIRD_PARTY_NOTICES.md) · [安全反馈](SECURITY.md)
