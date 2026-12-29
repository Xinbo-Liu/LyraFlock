# 实例配置与模型发布

工作台能连接哪些服务、各个模型用来做什么、哪个节点负责运行服务，都由下面三份实例配置文件决定。

如果只想调整智能体的职责或协作方式，请修改[智能体版本](../module_design/agent_management.md)。需要选择站点使用的模型时，请查看[模型配置](model_configuration.md)。要改动服务连接、节点分工或部署策略，再按下文找到对应的实例配置文件。

在业务节点上，管理员把实例配置保存在 `/etc/lyraflock/instances/<instance>/desired/` 下。修改后需重新编译并发布，改动才会生效。要查看正在使用的配置，请沿 `active.json` 找到对应的 `generations/<摘要>/` 目录。该目录保存了生成这一版配置时使用的源文件快照和运行文件。

## OCI 节点使用哪个 Docker 引擎

在 `desired/instance.json` 的 `nodes.<节点名>.docker_engine` 中填写本机 Unix socket、管理该 daemon 的 systemd 服务名及 Docker Engine ID。默认引擎和专用引擎使用相同结构。下例的三个值均需按目标宿主核对。

```json
{"endpoint":"unix:///run/team-blue/docker.sock","systemd_unit":"container-engine@blue.service","engine_id":"<实际 Engine ID>"}
```

用 `docker --host "$endpoint" info --format '{{.ID}}'` 读取身份。对于 socket 激活的服务，核对 `systemctl show "$service" -p TriggeredBy` 以及对应 socket 的 `Listen`、`Triggers`。独立 API 的首次安装只引用同一实例根。节点发布、管理挂载和开机接管从冻结分片派生实际端点与单元关系。

每个 OCI 节点在编译时都须具备完整登记。端点、服务或 Engine ID 与活动代不一致时，发布会在改动容器前停止。

## 配置改在哪里

| 要维护的内容                                                                                               | 编辑位置              | 使用者                                                       |
|------------------------------------------------------------------------------------------------------------|-----------------------|--------------------------------------------------------------|
| 实例与知识运行标识、节点和平台、应用与数据服务归属、Compose 模板、工作台安装参数、应用设置、凭据文件的位置 | `instance.json`       | 节点控制器、安装器及应用                                     |
| 推理服务、服务内的模型、用途绑定、物理容量、访问与中继路由                                                 | `models.json`         | 对话、评测、OCR、知识嵌入和工作台模型目录                    |
| 其他插件的部署声明                                                                                         | `plugins.source.json` | 编译器将这些声明与模型配置生成的 OCR 部分合为 `plugins.json` |

`service_ref` 标识实际推理服务，`capacity_ref` 标识共享的容量，`binding_ref` 标识一个用途的模型绑定。聊天和 OCR 可以共用服务与容量，各自保留适配器、访问范围、策略引用和凭据槽。使用同一物理容量的本机调用方挂载同一组锁文件。凭据正文保存在分配给该实例的受控文件中。

同一资源的工作台、知识服务和评测进程通过同一把门锁读取启用的容量和对应槽位清单。
单并发与多并发使用相同的格式。调用释放许可前不能切换容量。门锁、槽位或清单缺失、权限异常或内容漂移时，
请求停止派发，安装命令不会在线重建缺失的锁文件。排查时先核对服务挂载和受管目录的文件身份。

在工作台“模型配置 → 模型目录”展开“部署绑定与协议检查”，选择用途或服务后，列表显示模型和协议结果。展开模型行可查看适配器、凭据分配和检查时间。按服务浏览时，节点、容量和限流方式集中在“服务详情”。默认对话模型、推理档位修订和 OCR 策略保存在应用数据库中，受理后的任务与评测沿用各自的快照。知识嵌入引用知识候选锁批准的模型和运行组件。追加已有用途的模型可以随工作台发布；新增用途或协议须同时具备编译映射、运行时消费者和协议探针。策略编辑与快照语义见[模型配置手册](model_configuration.md)。

自建嵌入服务使用候选锁固定的 TEI 镜像。外部嵌入服务在 `knowledge_embedding.runtime_component` 登记实际组件，`services.<服务>.owner.image` 填运行容器的 Docker 镜像 ID。部署工具按当前知识候选文件的 SHA-256 查找已验证的外部镜像，编译和节点导入均使用这份记录。知识库继续使用同一模型、分词器、向量维数和归一化规则。接入新镜像时，用一份资料贯通入库、建索引及引用检索，再登记该候选与镜像的对应关系。[外部嵌入镜像记录](../../deploy/knowledge_base/external-embedding-images.json)

## 初始化 OCI 实例配置

在工作台节点准备独立的应用存储、知识实例和本机部署锁。部署锁是 root 持有的单链接普通文件，组和其他用户不可写。
`$staged` 中放入三份声明，分别是 `instance.json`、`models.json` 和 `plugins.source.json`。
应用项目使用本机核准的 Compose JSON，文件归 root、权限为 0600。镜像固定到摘要，服务标签登记本实例和运行引用。
工作台以只读方式挂载配置文件、插件目录和知识候选锁。使用新的模型投影目录与空容量目录。
将 `$instance_root` 指向尚不存在的实例管理目录，末级名称与声明的 `instance` 一致。父目录由 root 管理。

```sh
"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" config-compile --desired "$staged" --output "$generation"
```

核对返回的 `configuration_digest`，将完整值记为 `$expected`。按项目挂载声明放置本次编译的
`workbench.json`、`plugins.json` 和同一次构建的知识候选锁，并为工作台账户授予只读访问。
初始化会核对本机身份、模板摘要和挂载内容，安装实例命令、模型目录和容量选择器。

```sh
"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/deploy.py" config-init \
  --desired "$staged" --instance-root "$instance_root" --expected "$expected" --deployment-lock "$lock"
ctl="$instance_root/lyfk"
"$ctl" node apply
"$ctl" node status
```

初始化不会启动模型或写入协议通过回执。`node apply` 需要已登记的依赖服务就绪。工作台启动并且推理服务可用后，
按[模型目录与发布证明](#模型目录与发布证明)执行协议核验。核验前可以看到检查结果缺失。
若实例目录已存在，首装会退出。遇到写入或同步失败时保留目录和现场，核对已落盘记录及资源归属。

## 查看实例与节点

每个逻辑节点在 `instance.json.nodes` 中登记身份。`machine_id` 可填 `ssh-ed25519:SHA256:<指纹>`。在已验证的 SSH 连接上运行 `ssh-keygen -E sha256 -lf /etc/ssh/ssh_host_ed25519_key.pub`，将输出的 `SHA256:…` 与运维连接固定的主机指纹核对后登记。控制器和远端盘点程序均从本机公钥计算指纹。克隆主机可以保留相同的 Linux machine-id，前提是各自持有独立的 SSH 主机密钥。轮换主机密钥时须重新核对并登记指纹。

以 32 位小写十六进制登记的节点按 Linux machine-id 核验。匹配不到登记值或同时匹配多个节点时，控制器终止操作。两种身份都需要继续核对容器、镜像和角色归属。

在业务主机使用实例根下的 `lyfk`。以下示例将这个可执行文件的绝对路径记为 `$ctl`。软件包的 `deploy/deploy.py` 提供相同命令的机器接口，输出 JSON。运行配置命令的 `$DEPLOY_PYTHON` 是安装了工作台和应用依赖的发布解释器，`$RELEASE_ROOT` 指向相应软件目录。

```sh
"$ctl" config status
"$ctl" node status
```

需要从任意目录使用短命令时，可在宿主的 `PATH` 中安装一个由 root 管理的脚本。单实例可命名为 `lyfk`，多实例各用独立名称。将下面的 `<instance>` 替换为目标实例名。

```sh
#!/bin/sh
exec "/etc/lyraflock/instances/<instance>/lyfk" --operator "$@"
```

直接运行短命令或加 `-h` 都会显示当前发布的完整帮助。用 `lyfk model -h` 查看模型命令，用 `lyfk config status` 查看绑定实例的配置。发布切换会更新实例入口，宿主短命令继续指向同一路径。

`config status` 显示活动摘要和各服务的用途、节点及容量。`desired` 表示编辑区有可编译的待发布变更，`desired.invalid` 表示声明缺失或未通过编译。它还核对冻结分片、工作台挂载源、协议回执、物理槽位和中继的实际配置。有差异时返回非零。`node status` 通过本机机器身份选择活动分片，检查容器的实际镜像、运行和健康状态，并从工作台容器内回读登记文件的摘要。

## 在 OCI 实例发布变更

先确定变更范围，再从候选声明取得推理节点分片。`$generation` 是本次编译的输出目录。完全相同的产物可以重复使用，其他内容须另选目录。

```sh
"$ctl" config compile --output "$generation"
```

为每个共享推理节点采集与候选摘要匹配的回执。`$node` 取自 `instance.json` 中该节点的键，`$provider_host` 是已登记的 SSH 目标，`$receipts` 是本次回执的受控目录。以下管道从标准输入执行只读采样，复用推理主机上的 Python 3 和 Docker。每份回执绑定机器、分片摘要、容器身份、镜像、启动时间和健康状态，有效期为 15 分钟。

```sh
"$DEPLOY_PYTHON" "$RELEASE_ROOT/deploy/control_plane/configuration_provider.py" \
  --emit-script "$generation/node-$node.json" \
  | ssh "$provider_host" 'python3 -B -' > "$receipts/node-$node.json"
```

**更换端点或容量。** 修改 `models.json` 的 `relay.routes.<服务>.dial` 或 `capacities.<容量>.slots`，使用 `config publish`。控制器暂停共享受影响容量或路由的聊天、评测和 OCR 的新受理，等待在途工作及物理锁释放，再选择槽位或热加载中继。中继可连接私网 IP 和端口，也可连接中继容器 `/run/model-transport/` 下的 Unix 套接字。其他独立资源可继续使用。知识嵌入换址涉及索引验收，不能在该窗口内切换。

```sh
"$ctl" config publish --expected "$active_digest" --operation "$operation" --receipts "$receipts" --window 60
```

工作台节点回执中的 `permanent_deletion_bound` 表示当前 Web、网关、应用数据库代次和上传目录已登记。工作台与知识库项目镜像需要支持同一工作台维护合同。更新后用一份验收资料走完导入、引用回答、回收和永久删除，按原操作号核对每项清理义务。节点回执和资料删除结果分别核实。

**追加模型。** 在 `models.json` 中登记新的模型绑定，保留已有用途的顺序、首个聊天绑定和访问授权。
可引用已有凭据槽或登记新的槽。控制器只更新相关工作台服务的模型环境与插件投影。镜像、项目、挂载、
应用设置、数据服务、嵌入与其他插件须保持一致。

```sh
"$ctl" config add-models --expected "$active_digest" --operation "$operation" --receipts "$receipts"
```

`$active_digest` 是发布前 `config status` 返回的完整活动摘要，`$operation` 是本次操作的唯一标识。两种发布都支持用 `--window` 指定排空、切换与验证的窗口，默认 60 秒，范围为 1 至 600 秒。候选预检完成后开始计时。排空、消费者切换、中继重载与协议验证共用剩余时间，每条命令受此期限约束。切换失败后，恢复原配置和验证共用另一段同长度的窗口。

### 向工作台开放对话模型注册

在 `models.json.services.<服务>` 的生成服务中登记 `registration`，`adapter` 选择 `vllm_chat_http_v1`（默认）或 `ollama_native_http_v2`。`access` 沿用该协议聊天绑定的端点、允许主机及可选网段，`credential_slot` 引用已挂载的实例凭据槽，无需认证时填 `null`。原生 Ollama 的 `/api/chat` 使用无凭据连接。新服务可使用空的 `models`，编译声明时即检查其端点、允许范围和容量。

vLLM 和 Ollama 在 `registration.model_options` 按精确模型名声明 `tools` 与 `structured_output`。只有已验证的能力才填写 `"true"`，省略时关闭。vLLM 可另选 `template_profile`。以下是 vLLM 的 `model_options` 示例，模型名需与实际服务一致。静态绑定单独填写 `parameters.options`，安装时把已启用工具的模型列在首位。

```json
{
  "example-chat": {"template_profile": "standard", "tools": "true", "structured_output": "true"},
  "example-thinking": {"template_profile": "thinking", "tools": "true", "structured_output": "false"}
}
```

工作台注册时只取部署准许的选项，不能更改端点、凭据或容量。未声明工具的模型只可查看与配置。详见[模型能力和档位](model_configuration.md)与[图片识别能力](../plugins/ocr/README.md)。

服务允许列举时开放同前缀的 `GET /v1/models`（vLLM）或 `GET /api/tags`（Ollama）。每个物理服务各自登记所有者、镜像和容量，使用 `config add-models` 和对应推理节点的采样回执发布。共享中继上的独立服务可在 `relay.routes.<服务>` 设置路径前缀，如 `/services/generation-b`。多个物理服务共用中继地址时，在各自容量中指定 `resource_identity`。同一物理容量可由多项用途共用。中继沿用原协议的方法和请求体限制，服务端将此前缀映射到其实际上游。既有无前缀路由继续使用原路径。

在业务节点为该实例安装下面一对 systemd 单元。两处 `INSTANCE` 替换为同一实例标识。将 `PLUGIN_DIR` 替换为工作台 Compose 挂载到 `/run/plugin-config` 的宿主目录，`INSTANCE_ROOT` 替换为持有活动 `lyfk` 的实例目录。套接字属运行镜像中的工作台 UID，标准镜像使用 10001。启动后按数值 UID 设置属主，宿主无需为容器账户建立同名用户。服务进程随连接启动，从实例入口加载活动软件。更新控制器后无需改写单元。

```ini
# /etc/systemd/system/lyraflock-INSTANCE-model-registration.socket
[Socket]
ListenStream=PLUGIN_DIR/model-registration.sock
SocketMode=0600
ExecStartPost=/usr/bin/chown 10001 PLUGIN_DIR/model-registration.sock
Accept=yes
RemoveOnStop=yes

[Install]
WantedBy=sockets.target
```

```ini
# /etc/systemd/system/lyraflock-INSTANCE-model-registration@.service
[Service]
ExecStart=INSTANCE_ROOT/lyfk model-registration
StandardInput=socket
StandardOutput=socket
StandardError=journal
UMask=0077
```

执行 `systemctl daemon-reload` 和 `systemctl enable --now lyraflock-INSTANCE-model-registration.socket`。管理员随后可从模型目录进入注册页。[页面操作](model_configuration.md#在工作台注册模型)

宿主从活动配置取得服务地址与凭据引用，使用工作台的实际调用路径验证模型，vLLM 另需实测窗口。只追加模型名和聊天绑定时，复用已核验的物理推理分片与既有绑定回执，检查新绑定并补查缺少回执的绑定。服务归属、路由或容量变化时，按发布流程重新采样。

逻辑申请回执位于 `receipts/register-*/result.json`。进程中断后按本次申请及发布日志核实结果。
重新提交时会核对当前服务的模型绑定和权限。

## 验收与中断恢复

发布后运行 `config status` 核对活动配置与实际投影，再用 `node status` 检查工作负载。工作台的模型目录只展示已登记用途的协议回执。聊天检查响应模型与流终态，vLLM 使用 SSE，Ollama 使用原生 NDJSON。嵌入检查向量维数。专用 OCR 核对服务报告的模型、运行时与预处理版本，视觉对话绑定用文本请求检查 `/tokenize`。停用的 OCR 缺少凭据且收到 HTTP 401 时，回执显示未授权。

实例提供主对话看图时，发布后还需在 OCR 策略中启用对应的视觉绑定，再从主对话上传无文字图片核对回答及附件引用。默认文字 OCR 单独用文字图片核对。[图片识别的配置与验收](../plugins/ocr/README.md#会话看图与文字识别验收)

换址前，聊天还要核对关联评测。OCR 会计入排队或执行中的尝试、可继续提交的草稿，以及仍能按原快照重试的最新失败或取消尝试。已被后续成功重试取代的记录只用于追溯。

首次排空超时时恢复原有受理。切换后验证失败时，控制器尝试恢复原投影并复核；恢复失败会保留受影响用途的关闭标记。

同一操作在切换失败后重试时，先完成原配置恢复。返回 `restored` 和退出码 `1` 表示恢复完成，候选配置仍未发布。
确认服务状态后，可用原操作号和原预期摘要继续本次发布。恢复失败会保留关闭标记。

控制器使用操作记录对应的冻结源，保留另行编辑的草稿；继续发布所需的推理回执须对应冻结候选。已完成的操作会复核活动投影和节点角色后返回原回执。

## 通过 SSH 访问共享推理服务

采用 Unix 套接字连接共享推理服务时，业务节点保存实例声明、客户端私钥和证书。推理主机维护服务端的模型 API 路由、上游凭据和客户端证书信任。节点采样使用独立的运维 SSH 身份，程序经标准输入执行，回执回传业务侧。工作台发布目录、构建缓存和控制器均由业务节点维护。

以管理员配置的 SSH 别名为准。示例中的共享入口 `lyraflock-model-access` 接受主体为 `model-api` 的 SSH 用户证书。客户端固定推理主机的主机公钥，执行 `model-api` 后即可传送 HTTP 请求。推理侧的 `lyraflock-model-api.service` 按 `/etc/lyraflock-model-services/access/routes.json` 限制方法、路径和请求大小。OCR 服务校验调用方的模型访问凭据。

续签时，在客户端用 `ssh-keygen -L -f "$certificate"` 核对证书身份、序列号和到期时间。推理管理员使用 `/etc/lyraflock-model-services/access/client-ca` 签署工作负载公钥，保留 `model-api` 主体和空扩展。客户端用新证书发起独立请求，成功后原子替换传输服务使用的证书。提前撤销时，管理员将对应证书或序列号加入该账户的 `/etc/ssh/lyraflock-model-access.krl`。更换入口后，从业务侧分别验证生成、OCR、嵌入与重排，再退役已排空的旧连接。

## 原生工作台安装

用 `config-compile` 编译原生节点的三份声明，将输出目录通过 `--instance-generation "$generation"` 传给工作台安装器。`native-inputs.json` 绑定机器身份、实例和五份文件的摘要，安装器据此读取 `workbench.json`、`formal.env`、`plugins.json`、模型目录和容量配置。静态预检可直接核对冻结输入。

安装时在新实例锁内发布配置，环境文件归 root、权限 0600，插件文件归后端账户、权限 0400，模型目录归 root、权限 0444。安装器最后生成同目录的 `model-generation.json`，将所选配置摘要与模型目录的原始内容摘要绑定。

直接配置与编译声明均用于空环境首装。前端制品、TLS 和知识安装参数见[原生工作台安装手册](../../deploy/workbench_host/README.md)。

## 模型目录与发布证明

工作台通过只读投影展示部署绑定和协议检查结果，注册申请由宿主控制器发布。`model-generation.json` 由安装或发布事务生成，归 root、权限 0444；工作台只接受与该证明的配置摘要及目录内容摘要一致的投影，再按用途绑定读取协议检查结果。模型发布排空期间不显示已验证的协议回执。证明缺失、目录过期或文件损坏会显示对应状态，独立的模型策略查询和管理继续通过应用服务读取数据库。

首次完成 OCI 工作台启动后，或同版本模型目录、检查回执缺失时，在工作台节点执行以下命令。
`$ctl` 是实例入口，`$active_digest` 取自 `config status` 返回的当前活动摘要。

```sh
"$ctl" config restore-projections --expected "$active_digest"
```

命令持有实例部署锁，核对活动代的冻结源、消费者身份、挂载和容量，再执行协议检查并恢复模型目录、检查回执与发布证明。它保留数据库策略、编辑区和活动代；非投影漂移或尚未结束的发布窗口仍须按原发布操作处理。恢复失败后可沿同一活动摘要重试。
