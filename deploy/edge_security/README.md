# edge_security TLS、宿主 ACL 与网关生命周期

Caddy 在工作台网关容器中处理 TLS 连接。宿主机的 `DOCKER-USER` 规则只允许登记过的客户端 IPv4 地址（`/32`）访问指定的本机地址和端口。边缘服务根据实际部署拓扑为容器子网配置路径 MSS 规则。只有来源 ACL 和 MSS 规则均通过检查后，systemd 才会启动网关。

要查某个端口或网桥属于哪个节点，请参阅[节点与服务归属](../README.md#节点与服务归属)。在 Linux 主机上配置 HTTPS 监听地址和证书，请参阅[工作台安装手册](../workbench_host/README.md#https-证书核对)。

正式发布控制器在新 backend 启动前调用同一 ACL/MSS 原语，确保启动期外部 TLS 连接已经获得
MSS 保护；此时 edge unit 和 gateway 仍保持停止。续跑检查规则仍然有效，后续 systemd 启动幂等
接管规则。失败逆序恢复先删除新项目、证明网络端点为空，再清理自身规则；项目中还留有容器而
无法验证网关已经停止时拒绝清理。正式边缘服务进入提交点后，保全现场并按原计划恢复。

首次部署和中断恢复由 [`../deploy.py`](../deploy.py) 编排。边缘 install/runtime CLI 是控制器
调用的窄执行原语；直接调用仅用于 [break-glass](../OPERATIONS.md#break-glass) 故障处置，不能绕过
plan、candidate evidence、对象边界或失败清理条件。PKI 离线制备是发布前独立材料准备，不会启动或
替换生产组件。

<a id="输入输出与执行原语"></a>

## 配置输入、执行步骤和输出

输入来自以下当前定义：

- `DeploymentTlsBinding` 定义证书/私钥的宿主键、容器目标、owner、mode 与大小边界；
- `DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING` 与 `lyraflockEdgePublicIdentity/v2` 定义不挂载到服务的外部
  调用 IPv4 身份集合文件；单身份也使用单元素集合；
- [`../runtime-policy.json`](../runtime-policy.json) 是 iptables、systemd 生命周期和 PKI 的策略模板，
  TLS 与 Compose 定位字段由语义校验器核对；控制面结合 Profile 和部署布局生成实例策略并随 release 冻结；
- 当前 release 的 `deploy/.env` 保存实例项目名、精确宿主本地绑定集合、客户端 `/32` 集合与证书文件路径；
  本地绑定只供 Compose/ACL，不是证书身份；
- Profile 登记的 TLS 根还保存公共身份文档。其中的 IPv4 是客户端配置的 AI 地址，可经 NAT
  映射到不同的生产宿主本地接口；它不进入 backend/gateway 环境，也不携带发布端口；
- 控制器按冻结网络身份生成 `deploy/compose.production.yml`，将登记的宿主绑定指向同一个网关内部 TLS 端口。
- [`../../src/agent_contracts/runtime_topology.json`](../../src/agent_contracts/runtime_topology.json) 定义服务名、
  容器端口和地址偏移；正式子网由 Profile 选择，运行时读取 release 中冻结的实例拓扑。

### 安装输入与静止前提

控制器调用的安装原语是
[`../../scripts/operations/edge_security/install.py`](../../scripts/operations/edge_security/install.py)。
安装器从本次已登记的快照读取策略、运行源码、命令模块与入口模板，用已核验的解释器生成入口和 unit。
身份、解释器或渲染能力无法验证时停止。实例内和宿主命令入口绑定部署根与确切的 Python 版本。
命令名由 Profile 选择。入口通过固定 `/bin/sh` 启动
精确 Python 的隔离模式，再以 `execve` 和固定环境进入材料 release
的 `deploy.py --operator`，不依赖调用者 `PATH` 或用户 Python 环境。安装前的
有界语义探针会实际构建 Operator 命令 catalog，入口制品最后发布。

运行策略须登记 Operator source、executable 和 contract probe。安装器先核对所有目标和 systemd 单元的加载目录。
只有全部目标空闲时才通过同目录临时文件和硬链接独占创建，各目标所在文件系统须支持硬链接。
已完整写入同一套材料时只复核，目标缺失一部分、被占用或身份不符时停止。
失败清理只能移除本事务创建且身份仍一致的文件，不能按名称发现目标。

写入材料前，每个 edge unit 的 `systemctl is-active` 必须以正退出码结束，并精确输出 `inactive`、
`failed` 或 `unknown`；成功退出、信号终止、空输出、未登记文本、活动状态和过渡状态均停止安装。
预验证和安装都不会启用或启动 unit。

策略不定义解释器前缀或备用入口。安装后的运行原语是
[`../../scripts/operations/edge_security/runtime.py`](../../scripts/operations/edge_security/runtime.py)。

### 运行环境闭包

人工控制面、安装器、边缘 runtime 与独立 `docker logs` 进程共同使用策略 `control_path` 生成的最小
宿主环境，并固定 `DOCKER_CONTEXT=default`；不会继承调用者的 Docker endpoint、代理或 Python
路径变量。

### 可执行文件信任链

每次启动 Docker、Git、路由、systemd 或 iptables 原语前，控制边界逐级验证 PATH 目录、
alternatives 链和最终 executable 的实际信任链：策略 PATH 目录及祖先必须无链接；受控候选目标可穿过
root 管理的 merged-/usr 目录别名，但链接必须由 root 所有，实际目录必须由 root 独占且不可由
group/other 写入，最终规范文件仍须位于原登记 PATH。解析保持 PATH 首命中，不把目录别名登记为新
PATH，也不在首个不受信候选后回退；验证通过后执行 PATH 首命中绝对入口并保留多调用 applet 名称，
最终物理文件只用于信任证明。宿主工具名称由 runtime 共享
闭集登记，各调用角色只可收窄；最终有界进程边界自行解析，不接收上层提供的绝对路径。
`CURRENT_PYTHON` 固定使用发布解释器身份，不读取这条 PATH 信任链。安装目标的既有父链在
任何目录创建前执行同一证明，新目录建立后立即复核；无法证明时保持零外部命令和零安装写入。

### unit 角色与生命周期

运行 CLI 必须显式传入已安装策略路径，不保留隐式安装路径默认值。动态生成的 ACL 与 gateway unit
只调用该入口，不解析 env、容器标签或 iptables 文本：

- ACL 角色 unit 在 Docker 之后安装并复核入站 ACL 与容器子网 MSS 修正规则，且在停止顺序中
  晚于 gateway；
- gateway 角色 unit 依赖并绑定 ACL unit，确认 backend healthy 后解析唯一 gateway 容器，以
  `docker start --attach` 启动并持有其生命周期。

Compose 必须把 gateway 的 restart policy 固定为 `no`。Docker 或宿主重启时，ACL 与 gateway unit
都随 `docker.service` 停止和重启；逆序停止保证 gateway 先退出，入站 ACL 与 MSS 修正规则才可移除。
MSS 规则的来源子网只取策略登记的版本化拓扑 `network.subnet`，仅调整该子网 TCP SYN 报文的 MSS，
不允许原本被拒绝的流量。任何指针、标签、端口、只读 TLS 挂载、规则全集或容器数量漂移都会失败
关闭。gateway 的 Compose `config_files` 标签必须依次匹配策略投影的基础文件、已登记的知识查询文件
和可选的正式覆盖文件。启动程序读取策略、部署环境变量、release 指针、安装配置原件和 PKI 输入时，只接受链接数为一的普通文件。
程序通过文件描述符限制读取量，并在读取前后比对文件身份。systemd 每次启动 gateway 时都会重新检查 release 和 TLS 文件，
随后把宿主私钥所有者与 Docker inspect 返回的实际非 root 数字 UID 比对，不在脚本中复制容器 UID。

实例的 ACL 跳转和 MSS 规则必须唯一，且前置规则均能证明不会绕过本实例检查。既有单例的首跳与 MSS
首条保持原位；无法证明安全顺序时停止操作。发布和回收只修改自身精确对象，各表独立原子提交。

仓库不保存手写 `.service` 副本。unit 名称由 `DeploymentInstanceIdentity` 派生，控制文件路径由
`DeploymentLayout` 派生，两者写入冻结实例策略。类型化 `SystemdPolicy` 定义角色依赖，安装器据此渲染
启动顺序和逆序停止顺序。修改名称或目录规则时维护对应派生定义，修改生命周期时维护策略及其渲染语义，
不另存部署机专用路径或 unit 模板。

## 证书创建、签发与上线验证

公共身份文档使用 `{"schema":"lyraflockEdgePublicIdentity/v2","public_ipv4s":["10.20.0.10","10.20.0.11"]}`。
身份列表必须非空且唯一；叶证书的 SAN 必须与登记集合完全一致，不能包含额外的 DNS 或 IP 身份。
证书身份不包含端口。创建文档时，每个身份传入一次 `--public-ipv4`；单身份使用一个列表项。
PKI 签发、部署预检、状态读取和 TLS 探针均校验完整身份集合。

以下变量和命令示例按首次制备的生产 TLS 规范路径说明。叶证书续期在生产宿主的非活动受控目录
准备新私钥、CSR 和证书，签发与验证使用同一 PKI 入口；材料切换与回退按[叶证书续期](../../docs/governance/credential_rotation.md#叶证书续期)执行。

所有身份、RSA 位数、有效期和签名哈希只在
[`../runtime-policy.json`](../runtime-policy.json) 的 `pki` 节声明。以下变量只承载操作路径和
宿主身份，不定义策略；策略值必须从该文件读取，不能复制到其他脚本：

```text
POLICY_PATH=<当前 release 中 runtime-policy.json 的绝对路径>
CA_PASSPHRASE_FILE=<离线单行随机口令文件>
PRODUCTION_TLS_DIR=<生产宿主无链接 TLS 目录>
SERVER_PRIVATE_KEY=<PRODUCTION_TLS_DIR 与 DeploymentTlsBinding 私钥规范文件名组合的绝对路径>
SERVER_CERTIFICATE=<PRODUCTION_TLS_DIR 与 DeploymentTlsBinding 证书规范文件名组合的绝对路径>
SERVER_PUBLIC_IDENTITY=<PRODUCTION_TLS_DIR 与公共身份绑定规范文件名组合的绝对路径>
SERVER_CSR=<生产宿主受控 CSR 绝对路径>
PUBLIC_IPV4=<客户端实际配置并由证书 IP SAN 覆盖的一个 IPv4>
GATEWAY_UID=<Compose 当前 gateway 数字 UID>
GATEWAY_GID=<Compose 当前 gateway 数字 GID>
CERTIFICATE_UID=<DeploymentTlsBinding 证书宿主 owner UID>
CERTIFICATE_GID=<DeploymentTlsBinding 证书宿主 owner GID>
CERTIFICATE_MODE=<DeploymentTlsBinding 证书宿主 mode>
PRIVATE_KEY_MODE=<DeploymentTlsBinding 私钥宿主 mode>
ROOT_PRIVATE_KEY=<离线介质上的加密根私钥绝对路径>
ROOT_CERTIFICATE_PEM=<离线介质上的公开 PEM 根证书绝对路径>
CLIENT_ROOT_CERTIFICATE_DER=<交付客户端运维方的公开 DER 根证书绝对路径>
SERVER_RSA_BITS=<runtime-policy.json 中 pki.server_rsa_bits>
SERVER_COMMON_NAME=<runtime-policy.json 中 pki.server_common_name>
```

TLS 规范文件名、宿主 owner 和 mode 直接读取生成的
[配置参考](../../docs/governance/configuration_reference.md#tls-文件绑定)，不得在现场脚本中另存一份
固定值。私钥 owner 必须同时等于 Docker inspect 取得的 gateway 数字 UID/GID。公共身份文件由其
独立绑定要求 root 所有、`0400`；文件只保存 Schema 和公共 IPv4，不保存本地绑定或端口。

首次签发前，在生产 TLS 根中一次性创建公共身份文档。`PUBLIC_IPV4` 取客户端实际调用配置，不从
本机网卡、SSH 地址、证书现状或 `APP_PUBLIC_BINDINGS` 猜测。命令不覆盖既有文件；公共身份改变
必须作为证书身份轮换单独处理：

```bash
uv run python -B -m scripts.operations.edge_security.pki \
  --policy "${POLICY_PATH}" \
  write-server-identity \
  --public-ipv4 "${PUBLIC_IPV4}" \
  --output "${SERVER_PUBLIC_IDENTITY}"
```

根 CA 只在断网离线环境创建。口令文件至少 24 字节、无首尾空白且权限为 `0600`；根私钥不得进入
release、生产宿主、客户端主机或日志：

```bash
uv run python -B -m scripts.operations.edge_security.pki \
  --policy "${POLICY_PATH}" \
  create-root \
  --passphrase-file "${CA_PASSPHRASE_FILE}" \
  --private-key "${ROOT_PRIVATE_KEY}" \
  --certificate-pem "${ROOT_CERTIFICATE_PEM}" \
  --certificate-der "${CLIENT_ROOT_CERTIFICATE_DER}"
```

服务器私钥必须在生产宿主的受控目录生成，不能在离线 CA 主机代生或经网络传输。OpenSSL 命令使用
策略中的 `server_rsa_bits` 与 `server_common_name`；签发器还会独立拒绝位数不符的 CSR。CSR
可以离开生产宿主，私钥不可以：

```bash
umask 077
openssl genpkey \
  -algorithm RSA \
  -pkeyopt "rsa_keygen_bits:${SERVER_RSA_BITS}" \
  -out "${SERVER_PRIVATE_KEY}"
openssl req \
  -new \
  -key "${SERVER_PRIVATE_KEY}" \
  -subj "/CN=${SERVER_COMMON_NAME}" \
  -out "${SERVER_CSR}"
chown "${GATEWAY_UID}:${GATEWAY_GID}" "${SERVER_PRIVATE_KEY}"
chmod "${PRIVATE_KEY_MODE}" "${SERVER_PRIVATE_KEY}"
```

公共身份文档与 CSR 都是可传输的公开材料；生产私钥仍不得离开宿主。离线签发入口只从该身份文档
取得完整证书 IP SAN 集合；宿主本地绑定不属于签发输入。它在同一个冻结时刻确认根证书当前有效，且拒绝签发
超出根证书有效期的叶证书：

```bash
uv run python -B -m scripts.operations.edge_security.pki \
  --policy "${POLICY_PATH}" \
  sign-server-csr \
  --passphrase-file "${CA_PASSPHRASE_FILE}" \
  --root-private-key "${ROOT_PRIVATE_KEY}" \
  --root-certificate "${ROOT_CERTIFICATE_PEM}" \
  --csr "<从生产宿主受控传入的 CSR>" \
  --identity-file "<从生产宿主受控传入的公共身份文档>" \
  --output "<返回生产宿主的服务器证书>"
```

服务器证书返回生产宿主后，写入 `${SERVER_CERTIFICATE}`，并按 `DeploymentTlsBinding` 设置宿主
owner 和 mode。服务器私钥继续保持实际 gateway UID/GID 所有，并使用同一绑定声明的私钥 mode。
两个文件都必须是无链接、只有一个硬链接的普通文件：

```bash
chown "${CERTIFICATE_UID}:${CERTIFICATE_GID}" "${SERVER_CERTIFICATE}"
chmod "${CERTIFICATE_MODE}" "${SERVER_CERTIFICATE}"
chown "${GATEWAY_UID}:${GATEWAY_GID}" "${SERVER_PRIVATE_KEY}"
chmod "${PRIVATE_KEY_MODE}" "${SERVER_PRIVATE_KEY}"
```

正式启用前必须在具备项目 Python 依赖的受控环境运行正式验证，且 `--server-private-key` 必须指向
将被 Compose 挂载的那一个文件。该命令同时验证根自签名、当前有效期、叶证书有效期不越过根、
RSA/哈希、完整 IP SAN 集合、serverAuth、根签名和服务器公私钥匹配，只输出公开证书指纹：

```bash
uv run python -B -m scripts.operations.edge_security.pki \
  --policy "${POLICY_PATH}" \
  verify-server \
  --root-certificate "${ROOT_CERTIFICATE_PEM}" \
  --server-certificate "${SERVER_CERTIFICATE}" \
  --server-private-key "${SERVER_PRIVATE_KEY}" \
  --identity-file "${SERVER_PUBLIC_IDENTITY}"
```

将 `${CLIENT_ROOT_CERTIFICATE_DER}` 和根证书 SHA-256 指纹通过两个独立的受控渠道交付客户端维护人员。
客户端核实证书指纹后，再按实际浏览器或操作系统的要求配置信任。
根 CA 轮换必须重新交付证书与独立指纹，并约定明确切换窗口，不能静默覆盖旧根。

## 站点与客户端的职责

- 网关负责 TLS 和网络来源限制。应用使用工作台账号、浏览器会话和当前权限核验每次操作。
- 客户端使用登记的工作台 HTTPS 地址，浏览器须信任站点证书。管理员和成员共用同一个站点。
- 每项来源都要核实到实际 IPv4 `/32`。文件名、ARP 邻居和推测网段均不能证明访问资格。
- 不提供公网证书自动签发、动态多来源 allowlist、IPv6 发布、临时 HTTP 兼容端口或绕过 ACL 的
  维护监听。

## 修改影响与验证

本目录保存操作说明；执行实现位于 `scripts/operations/edge_security`。验证按实际受影响的行为选择文件或节点：

| 改动范围                     | 测试入口                                           |
|------------------------------|----------------------------------------------------|
| 证书身份、签发及有效期       | `tests/unit/runtime/test_edge_security_pki.py`     |
| 安装材料、权限及入口发布     | `tests/unit/runtime/test_edge_security_install.py` |
| ACL、MSS 与 gateway 生命周期 | `tests/unit/runtime/test_edge_security_runtime.py` |
| 容器文件和挂载合同           | `tests/security/test_deploy_container_files.py`    |

例如，PKI 改动可运行 `uv run python -B -m pytest -q tests/unit/runtime/test_edge_security_pki.py`，
范围明确时选择其中相关节点。供应链输入变化时运行 `uv run python -B -m scripts.release.supply_chain --check`；
文档链接变化时运行 `uv run python -B -m scripts.docs.check_document_links`。

正式启用还必须依次证明：ACL unit active、本实例受管链是 `DOCKER-USER` 中唯一且无前置绕过的跳转、
正式容器子网 MSS 修正规则位于 `mangle/FORWARD` 的有效前缀且唯一、规则计数器被真实出站握手命中、非允许来源超时或拒绝、
允许来源完成 TLS 握手、TLS 1.0/1.1 失败、TLS 1.2/1.3 成功、证书 SAN 与公共身份文档一致、宿主
本地绑定确实属于生产机，以及
Docker 重启后 gateway 不会早于 ACL 启动且 MSS 修正规则自动恢复。

使用[客户端 HTTPS 验证指南](CLIENT_TLS.md)核对证书、来源、实际网络路径、登录和同源请求。
不要为了排查故障跳过证书验证或扩大来源范围。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- [CLIENT\_TLS.md](CLIENT_TLS.md) — 请在用户实际使用的网络中打开登记的站点地址，验证工作台、管理页和同源 API 都能通过该地址访问。先确认客户端信任站点证书，再检查工作台账号有没有相应权限。有关部署角色和防火墙规则，请参阅网关运维。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
