# 单机工作台容器版

本手册适用于 Linux amd64 上的全新安装。运行工作台需要 Docker Engine 和 Compose 插件，无需克隆源码、安装 Python 或下载模型。环境须支持命名卷子目录、健康依赖和本地文件锁。每个数据卷所在磁盘至少留出 2 GiB，另计镜像、数据增长及备份空间。

## 首次安装

### 在线一键安装

在本机 Linux amd64 Docker Engine 和 Compose 插件可用的交互式 Bash 终端中操作。另需 curl、GitHub CLI（gh 2.102.0 或更新稳定版）、jq、iproute2 的 ss、awk、grep 和 GNU coreutils。确保能访问 GitHub、验签信任根服务、GHCR 和 Docker Hub。公开发行无需登录仓库。安装命令以当前用户权限运行，该用户须能直接操作本机 Docker。

1. 在只允许本人写入的空目录中打开 Bash。目录中也不能有隐藏文件。使用本机 Docker 的 Unix 套接字，勿设置 `COMPOSE_*`。默认端口 8443。若端口被占用，可先执行 `export LYFK_PORT=28443` 指定空闲端口。命令在当前目录下创建 `lyraflock`，把带随机后缀的项目名和端口写入其中的 `.env`。请保留该文件。
2. 在 [GitHub Releases](https://github.com/Xinbo-Liu/LyraFlock/releases) 选择提供 `install.sh` 的稳定版，确认仓库与版本后复制说明中的整行安装命令。命令先完整下载入口并核对 SHA-256，脚本已固定仓库、标签和提交，无须追加参数。请勿改成 `curl | bash`、直接运行仓库模板或拼接其他版本的附件。
3. 两次输入相同的 15 至 256 字符管理员口令。等待服务健康，核对终端显示的证书指纹，以 `admin` 登录。地址只对安装主机的回环接口开放。远程使用请按终端提示在客户端建立 SSH 转发，将示例中的用户和主机换成实际值。

安装进程固定使用预检时的本机 Docker 套接字，不修改默认上下文。入口或附件下载、校验、验签失败不会启动服务。检测到已有目录、同名项目容器、网络、数据卷或端口占用时，入口会拒绝继续。请勿删除旧卷腾出名称，也不要并发争用同一端口。

在线命令已完成初始化和启动。运行 `cd lyraflock`，在同一 Docker 引擎上进行[日常操作](#日常运行)或[接入首个文本模型](#可选接入首个文本模型)。请勿在该目录中再次执行发行页命令。

如果已显示安装目录后中断，请保留原目录和全部数据，进入该目录，参考下方中断说明和 `docker compose ps -a` 核对状态。首次拉取失败或口令输入中断时，在确认原卷完整且没有另一项安装进行后，执行下方标准启动命令。数据库初始化中断、卷组缺失或身份不符时请停机核查。重复执行发行页命令不会覆盖目录、恢复服务或升级。

### 手动下载与离线安装

仅在手动安装或使用离线包时执行本节。准备独立空目录、未占用的 Compose 项目名和本地命名卷。不要复用原生单机、受管项目或其他 PostgreSQL 数据目录。按手头的发行文件选择下列一种方式。仓库源码中的 `compose.template.yaml` 含镜像占位符，不能代替发行包内的 `compose.yaml`。

- **已收到离线安装包**。先将整个 tar 文件的 SHA-256 与交付记录核对，一致后再解包。进入含 `compose.yaml` 的目录，确认 `IMAGES` 中的本地标签没有被其他项目占用，执行 `sha256sum -c SHA256SUMS && docker load -i images.tar.gz`。离线版只使用已导入的镜像。保留同批次的 `IMAGES`、`SOURCE`、`compose.yaml` 和 `maintain.sh`，迁移时仍需使用。
- **从正式发行页安装**。按同一 GitHub Release 的「下载与验签步骤」，用 `SHA256SUMS.jsonl` 验证 `SHA256SUMS` 的来源，逐项核验 `compose.yaml`、`release-manifest.json`、`maintain.sh` 和 `workbench-guide.md`。四项都通过后保留这些文件。只有下载了清单中的全部附件时，才直接运行 `sha256sum --strict -c SHA256SUMS`。Compose 会按摘要拉取镜像，也可提前执行 `docker compose --profile admin pull`。

在 `compose.yaml` 所在目录执行以下命令。默认端口为 8443。若端口已占用，先在该目录的 `.env` 中写入一行 `LYFK_PORT=28443`，选用 1024 至 65535 之间的空闲端口。安装后如需改端口，请按下文的停机维护步骤操作。

```sh
docker compose run --rm setup && docker compose up -d --wait
```

按提示两次输入相同的 15 至 256 字符管理员口令。记下终端显示的地址和站点证书 SHA-256 指纹。在同机打开 [工作台](https://127.0.0.1:8443/)，核对自签证书指纹，以 `admin` 登录。远程使用时，先建立到宿主回环地址的同端口 SSH 转发，例如 `ssh -N -L 8443:127.0.0.1:8443 user@host`。自定义端口时同步调整转发和浏览器地址。

自动化首装可将一行 UTF-8 口令从受保护的标准输入送入 `docker compose run --rm -T setup --password-stdin`，成功后再启动。不要把口令写入命令参数、环境变量、Compose 文件或日志。

## 日常运行

| 操作 | 命令 |
| --- | --- |
| 检查容器健康 | `docker compose ps -a` |
| 查看安装版本、模型登记状态、证书期限及站点指纹 | `docker compose run --rm --no-deps setup status` |
| 停止 | `docker compose stop` |
| 启动或同版重建 | `docker compose up -d --wait` |
| 复核现有安装 | `docker compose run --rm setup` |
| 排查启动失败 | `docker compose logs --tail 50 prepare db web` |

常驻服务只有 `web` 和 `db`。准备任务 `prepare` 成功后退出码为 0。Web 以 UID 10001 运行，通过实例专属 TLS 证书连接数据库。数据库端口不对宿主发布。安装记录不代表服务在线，健康状态以 `ps` 为准。

保留原目录、项目名、发行文件和全部六个命名卷。在原目录重跑 `docker compose run --rm setup` 只复核已完成的实例，不重置管理员。若建库或创建账号期间中断，使用原口令和相同镜像重试。若数据库文件初始化中断、缺卷或实例身份不匹配，请停机保留现场，核对卷组和安装记录。不要执行 `down -v`、调换单个卷或直接替换镜像。当前不支持跨版本升级或团队知识库。

## 可选接入首个文本模型

无模型也能登录并管理会话。执行任务前，先准备一个 Web 容器可达且证书受该容器信任的 HTTPS Ollama 或 vLLM 服务。容器的回环地址指向容器自身。先处理完运行中、排队或等待补答的任务和待调度的协作组。保持 `db` 运行，只停止 `web`。

**首次登记前选好模型能力。** 下例默认只支持对话。若需调用工具或生成文件，确认模型和服务支持原生工具调用及续接后，将第二步改为 `docker compose run --rm --no-deps setup model --tools`。服务支持 JSON Schema 响应时还可加 `--structured-output`。只指定这些开关时仍按提示输入服务信息。生效后不能通过安装命令更换服务或修改能力。

```sh
docker compose stop web
docker compose run --rm --no-deps setup model
docker compose up -d --wait
docker compose run --rm --no-deps setup status
```

按提示输入服务类型、HTTPS 地址和模型名。使用域名时还须指定允许连接的单个 IP。vLLM 还需提供实际上下文窗口，凭据可隐藏输入。不要把凭据写入地址。可用 `docker compose run --rm --no-deps setup model --help` 查看自动化参数。

首次验证时 Web 发送固定的短测试消息，不发送用户会话。`active` 表示模型已登记。全新安装只有管理员账号。由管理员创建普通成员账号后，使用该成员登录并发起任务。验证请求中断后重启不会重复调用模型。

显示 `failed` 时仍可登录。检查网络、证书、服务地址和凭据后，重复以上四步，在第二步的 `setup model` 后加 `--replace-pending` 并重新指定所需能力。此命令只允许修正尚未生效的配置。

## 停机维护

先处理完所有任务，运行 `docker compose stop`。证书有效期一年，建议在到期前 30 天内续签。每次只做一项变更。

- 运行 `docker compose run --rm --no-deps maintenance renew` 同时更新站点和数据库证书。重新连接时核对新的站点指纹。
- 运行 `docker compose run --rm --no-deps maintenance port 18443` 修改端口。成功后将 `.env` 中的 `LYFK_PORT` 更新为 `18443`，并确认当前终端没有旧值覆盖它。可选范围为 1024 至 65535。

若变更中断，保持停机，用原端口和同一条命令重试。变更完成后运行 `docker compose up -d --wait`。

## 加密备份与同机迁移

仅支持将**保持停机且未变化的原卷组**迁移到同一 Docker 引擎上的新项目。恢复时要用原容器定位源卷，并核对发行文件、数据库检查点、账本与各卷内容。原卷丢失或已发生后续写入时无法恢复，不能把此功能用于灾难恢复或历史回滚。

在 Docker 宿主机的原发行目录、原项目和原端口下操作，保持数据库运行，先处理完所有任务。为本次操作准备两个互不嵌套、由 root 持有且权限为 0700 的空目录，分别存放备份和密钥。备份目录需容纳临时副本、明文归档和密文，建议至少预留源数据三倍的空间，另计新项目的卷。明文归档必须小于 64 GiB。

以下示例需使用 Bash。以 root 身份创建两个目录，确认 `lyfk-restored` 是未使用的新项目名。备份和恢复都成功后才能启动目标项目。

```sh
install -d -m 0700 /srv/lyfk-backup-01 /srv/lyfk-keys-01 &&
bash maintain.sh backup /srv/lyfk-backup-01 /srv/lyfk-keys-01 &&
bash maintain.sh restore /srv/lyfk-backup-01 /srv/lyfk-keys-01 lyfk-restored &&
docker compose -p lyfk-restored up -d --wait
```

备份会停止 Web、检查待处理任务和待调度的协作组、停止数据库，再离线加密。即使协作组还没创建首个任务或正在两步之间等待调度，检查也会拒绝备份，Web 保持停止。请先执行 `docker compose up -d --wait`，处理完任务与协作组再备份。

备份成功后分别保管 `snapshot.enc` 和 `manifest.json` 所在目录以及含 `snapshot.key` 的密钥目录。意外中断后保护好可能含明文的 `.snapshot-*` 目录，确认进程已退出并核对路径后再清理。

恢复成功后只启动新项目。确认登录和数据正常，将后续命令固定到新项目，例如在 `.env` 中设置 `COMPOSE_PROJECT_NAME=lyfk-restored`。保留停机的原项目供核对，避免两个实例同时写入。若决定放弃迁移且目标尚未启动，可启动原实例，后续迁移需要重新备份。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- [compose.template.yaml](compose.template.yaml) — 单机工作台的安装、运行和停机维护服务。
- [install.sh](install.sh) — 单机首装入口模板。冻结时写入发行身份，下载验签后交给 Compose 和 setup。
- [maintain.sh](maintain.sh) — Linux 单机工作台的停机备份及同版迁移。数据库校验与归档逻辑均由离线安装工具执行。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
