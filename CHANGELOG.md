# 更新日志

这里介绍各版本的主要变化、安装方式和使用限制。查看当前源码对应的应用版本，请参阅[版本信息](release/current.json)。

## v1.0.0

LyraFlock 首个正式版本支持在 Linux amd64 上用 Docker Compose 一条命令安装单机工作台。正式附件和该版本的安装命令以主仓库的 [GitHub Releases](https://github.com/Xinbo-Liu/LyraFlock/releases) 为准。仅有源码或版本号时，请勿直接执行仓库中的安装模板。

### 安装与维护

- **在线首装**　按[单机容器手册](deploy/standalone/README.md#在线一键安装)准备工具。在空目录执行发行页的整行命令，只需设置管理员口令。入口核对脚本摘要和发行清单的来源，Compose 按摘要拉取镜像并启动服务。无需克隆仓库或自行构建。
- **离线或手动安装**　已取得独立容器离线包或已核验的发行附件时，请按[对应流程](deploy/standalone/README.md#手动下载与离线安装)准备镜像和配置。原生 Linux 单机包自带 Python 和 PostgreSQL，使用[原生安装指南](deploy/quickstart.md)。
- **首次登录**　单机版默认仅在安装主机的回环地址提供 HTTPS。安装和登录无需 GPU 或模型。执行任务前请接入文本服务，模型权重和推理服务需另行准备。
- **应用数据库**　单机容器版使用锁定摘要的官方 PostgreSQL 18.7 Bookworm 镜像，数据库仅连接项目内部网络。数据库 TLS 使用本实例首装生成的证书和密钥。
- **数据保护**　仅支持全新安装，不支持从预发布版覆盖升级或跨版本恢复。容器版仅支持[同一引擎上的同版停机迁移](deploy/standalone/README.md#加密备份与同机迁移)，须保留原容器和未改变的原卷组。原生包的备份只能恢复到[同一构建的独立空目标](deploy/quickstart.md#停机备份和同版恢复)。
- **运行时风险**　本版固定使用 Python 3.12.10，作为[安全例外](release/README.md#联网安全准出)保留。该版本不包含后续补丁版的全部安全修复。请保留单机回环监听，评估使用不可信输入的风险，并按发行页的物料清单核对组件版本。

### 工作台

- **智能体管理**　个人用户可以[创建和试用智能体](docs/getting_started.md#创建自己的智能体)。组织管理员和平台管理员可以发布共享版本。发布新版后，系统此前接收的任务仍使用原版本。
- **执行与协作**　你可以让智能体独立完成任务，随时[查看进度或补充信息](docs/getting_started.md#查看任务与补充信息)，也可以让多个智能体[按步骤协作](docs/getting_started.md#让多个智能体协作)。协作时可以手动安排分工，也可以由系统拟定计划。某一步有变化时，可以只重做受影响的部分。
- **可选功能**　根据团队需要启用[文档与图片处理](docs/examples/README.md)、团队知识库和 [MCP 工具](docs/plugins/mcp-operations.md)。具体能用哪些功能，取决于部署方式、已接入的服务和用户权限。
- **团队部署**　单机版不启用团队知识库。需要组织共享、知识发布或集中管理插件时，请按[受管部署指南](deploy/workbench_host/README.md)配置并检查各项功能的[服务条件](docs/governance/capabilities.md)。

[源码制包](docs/development/workbench_package.md) · [项目许可](LICENSE) · [第三方说明](THIRD_PARTY_NOTICES.md) · [安全反馈](SECURITY.md)
