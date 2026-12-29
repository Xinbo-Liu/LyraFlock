# 用 Linux 单机包安装工作台

这份指南介绍如何在 Linux amd64 上安装工作台、登录管理员账号、连接文本服务，并让一个已发布的智能体完成任务。如果已有站点账号，请直接使用管理员提供的地址登录，跳到[运行第一项任务](#确认智能体可以执行任务)。[English quick start](#english-quick-start)

单机包不启用团队知识库。若要为组织提供站点、发布知识或统一管理插件，请参阅完整源码中的受管工作台安装手册。

[安装与首次登录](#从空目录登录) · [接入模型](#接入第一个文本服务) · [运行诊断](#日常操作) · [备份与恢复](#停机备份和同版恢复)

单机包内附有本指南和[资料引用练习](../docs/examples/README.md)。想创建、试用智能体或安排多个智能体协作，请参阅完整源码中的 `docs/getting_started.md`。

<a id="先准备"></a>

## 安装前的准备

- 从可信来源获取 Linux amd64 工作台安装包，并通过独立渠道确认它的 SHA-256 校验值。以下命令以 `lyraflock-linux-amd64.tar.gz` 为例，执行时请换成实际文件名。这些命令不适用于源码压缩包或受管部署使用的 OCI 归档。
- 项目曾在未配备显卡的 Ubuntu 24.04 amd64 虚拟机上验证过登录功能。请根据所用构建版本的系统要求，启用 systemd，备好 util-linux、OpenSSL 和系统基础运行库。使用有 sudo 权限的账号操作。单机包已包含网页、Python 和 PostgreSQL。安装工作台无需另装 Node、容器引擎、模型或显卡驱动。
- 选择一个空闲的本机回环端口，默认为 8443。程序将安装到新目录 `/opt/lyraflock`。默认数据目录是 `/var/lib/lyraflock`。如果该目录已存在，必须为空且只有 root 能访问。安装目录与数据目录必须分开。两条路径的各级上级目录都必须由 root 管理，普通用户不得有写权限。请使用不含空格和链接的绝对路径。目录内不得嵌套挂载其他文件系统。
- 数据盘可用空间不足 2 GiB 时，程序无法初始化。请根据预计的文件量，为数据库、日志、备份和恢复副本另留空间。如需使用嵌入服务、知识发布、独立推理服务或受管插件，或要为多人提供网络访问，请另行规划部署。

<a id="从空目录登录"></a>

## 安装工作台并首次登录

在下载目录中运行下面的命令，将输出与可信清单中的 SHA-256 逐字比对。如果另附同名 JSON 文件，还要核对 `archive`、`size_bytes`、`source_commit` 和 `sha256`。确认安装包来源可信、校验值一致后再继续。下载文件、配置和日志都应放在解压目录之外。

```sh
sha256sum lyraflock-linux-amd64.tar.gz
```

请确认 `/opt/lyraflock` 还不存在。解压后，在安装目录的顶层应该能找到 `lyfk`、`manifest.json`、`DEPENDENCIES.txt` 和本手册。如果找不到，请检查下载的是哪种安装包、解压到了哪个目录。

```sh
sudo mkdir -m 755 /opt/lyraflock
sudo tar --no-same-owner -xzf lyraflock-linux-amd64.tar.gz -C /opt/lyraflock
cd /opt/lyraflock
```

工作台和数据库用独立的低权限身份运行。安装目录请保持 `0755`，并保留包内程序和文件的原始权限。若预检提示服务身份无法访问安装材料，请核对安装目录权限，必要时在新目录重新解包。不要放宽数据、备份或密钥目录的权限。

接下来的命令都在刚解压的安装目录中执行。每一步成功后再执行下一步。如果需要改用其他端口或数据目录，请先阅读命令下方的参数说明。

```sh
sudo ./lyfk instance check
sudo ./lyfk instance init
sudo ./lyfk instance status
```

`check` 会检查安装包、路径和端口，并列出安装计划。这一步不会预留端口，也不会调用模型。初始化时会重新分配内部端口，请以最终输出为准。如需更改工作台的访问端口，请在前两条命令中都加上 `--port 9443`。如果自行指定数据目录，请在每条命令中使用相同的 `--data /绝对路径`。实际路径只能包含英文字母、数字、点、下划线、连字符和斜杠。

`init` 会提示你为首位管理员（默认为 `admin`）设置口令。口令长度为 15 至 256 个字符，输入时屏幕上不会显示。自动安装时，可用 `--password-file` 指定一个只有 root 能访问的单行文件。完成后请移交或清理临时凭据。安装器会创建独立数据库、角色、密钥和服务身份，生成有效期为一年的站点证书，并在安装成功后立即启动服务。

确认 `web` 和 `postgres` 为 `true`，`health.http` 和 `readiness.http` 均为 200。在同一主机打开输出的地址，默认 `https://127.0.0.1:8443`。首次使用自签名证书时，先通过受信终端取得 `certificate_sha256`，与浏览器展示的叶证书 SHA-256 逐字节核对，再按本机策略信任该站点证书。指纹不同、过期或地址不符时停止。请勿导出私钥或关掉 TLS 校验。

使用 `init` 输出的 `administrator` 账号和刚设置的口令登录。能打开工作台并查看账号，就说明安装成功。如果 `model_configured` 为 `false`，还需要配置模型才能开始对话。如遇服务或探针异常，请先运行[运行诊断](#日常操作)，不要重复初始化。

单机包只监听本机回环地址。如果工作台安装在远程主机上，可以在自己的电脑上运行 `ssh -N -L 127.0.0.1:8443:127.0.0.1:8443 user@host`。请把示例中的账号和主机换成你有权登录的目标。建立隧道后，在浏览器中打开上面的回环地址即可。如果改过端口，请同时调整隧道两端的端口。要为整个组织提供 HTTPS 访问，请改用受管部署，并配置站点、证书和网络访问范围。

## 接入第一个文本服务

准备一个获准使用的 Ollama 或 vLLM 服务。连接前请确认由谁提供服务、服务地址、模型标识以及数据保留规则。服务会收到你的问题和获准使用的上下文，其中可能包含附件摘录。平台不会下载模型权重。服务离线时，平台也不会自动切换到其他服务。

下面两种配置方式任选其一。把示例中的模型标识换成服务实际提供的名称。如果已经安装工作台，但还没配置默认模型，请先确认没有正在执行或排队的任务，再停止实例并运行 `model`。配置成功后，实例会自动启动。如果安装前服务就已就绪，可以在执行 `check` 和 `init` 时使用同一组模型参数，跳过 `stop` 和 `model`。

```sh
sudo ./lyfk instance stop
sudo ./lyfk instance model --provider ollama --endpoint http://127.0.0.1:11434 \
  --model local-chat --timeout-seconds 240
```

使用 vLLM 时，请将 `--context-length` 设为服务实际支持的上下文长度。下面的示例假设服务监听本机的 8000 端口，上下文长度为 32768 个词元。

```sh
sudo ./lyfk instance stop
sudo ./lyfk instance model --provider vllm --endpoint http://127.0.0.1:8000 \
  --model local-chat --context-length 32768
```

- 连接本机回环 IP 时可以使用 HTTP。连接远程服务必须使用 HTTPS 和有效证书。使用域名时，还要通过 `--address` 明确指定允许连接的实际 IP。如果需要凭据，请用 `--credential-file` 指向只有 root 能访问的文件。请勿将凭据写入 URL、命令或日志。
- 只进行文字对话时，无需额外启用其他功能。确认模型能调用工具并根据工具返回的结果继续回答后，才可使用 `--tools`。确认模型能按 JSON Schema 返回结果后，才可使用 `--structured-output`。Ollama 的上下文长度由服务端配置，静态调用时限可设为 1 至 600 秒。vLLM 的调用时限由工作台的模型档位控制。
- `model` 只能用于首次登记，不会覆盖已登记的服务。运行 `sudo ./lyfk instance diagnose`，查看 `model_configured`、`chat.provider`、`chat.declared_tools` 和 `chat.declared_structured_output`。这些字段说明配置中启用了什么。要确认模型能否正常回答，还需要执行下一步测试。

打开「模型配置」→「模型目录」，找到目标模型，在「文本检查」中选择「检查文本生成」。这一步会实际调用模型，可能产生费用。检查通过后，[发送一条测试消息](#确认智能体可以执行任务)，观察回答能否逐步显示、任务能否完成，以及能否从历史对话中找回回答。若检查失败，请查看服务地址、凭据、服务状态和上下文长度。工具调用、OCR 和知识检索要分别测试。

## 确认智能体可以执行任务

登录后打开「智能体」，选择可用的已发布角色，点「开始对话」。可以发一条只需文本的请求，例如“把周三联调、周四复核、周五交付整理成按日期排序的清单”。

确认回答列出了三项安排，且日期顺序正确。再从「最近对话」重新打开这段对话，并在「任务中心」找到同一项任务。如果没有可选的智能体，先检查登录账号和智能体的发布状态。如果选好智能体却收不到回答，请检查[文本服务配置](#接入第一个文本服务)。需要使用附件、协作或外部工具时，请分别测试这些功能。

## 日常操作

| 目的                         | 在安装目录执行                  |
|------------------------------|---------------------------------|
| 查看运行状态、存储和建议操作 | `sudo ./lyfk instance diagnose` |
| 只停服务，保留账号和数据     | `sudo ./lyfk instance stop`     |
| 启动已有实例                 | `sudo ./lyfk instance start`    |
| 停止后重新启动               | `sudo ./lyfk instance restart`  |

工作台和数据库使用临时 systemd 单元。主机重启后，请手动执行 `start`。数据库只监听回环地址。查看日志时，先用 `diagnose` 找到单元名，再在本机运行 `sudo journalctl -u 单元名`。向别人提供日志前，请移除个人资料、路径、网络信息和凭据。

如果启动失败，先查看进程、端口、磁盘和服务日志。如果数据目录已经存在，**不要再次初始化**。已有实例记录时，请使用原安装包，在原目录中执行 `status` 和 `start`。发现数据不完整时，请保留现场，查明原因后再恢复。不要把其他文件放进安装目录，否则清单检查会失败。

## 停机备份和同版恢复

以下操作只适用于这份单机包。示例备份默认数据目录 `/var/lib/lyraflock`。如果你另选了数据目录，请在 `stop` 和 `backup` 中用 `--data` 指向原实例，恢复和验证时则指向新的目标目录。

备份前请暂停提交新任务，等待现有任务结束，并确认没有其他进程在写入数据。示例使用两个新建且访问受限的目录。实际使用时请单独保管密钥。备份中包含数据库、服务凭据、站点身份信息和实例目录中的文件，不包含外部模型和远端系统，也不能用来恢复受管知识库。

```sh
sudo mkdir -m 700 /var/backups/lyraflock-data /var/backups/lyraflock-keys
sudo ./lyfk instance stop
sudo ./lyfk instance backup --archive /var/backups/lyraflock-data/site.enc \
  --key-file /var/backups/lyraflock-keys/site.key
```

记录输出的 `commit`、`sha256` 和文件大小，在独立位置保存原安装包及可信摘要。每次用不同的新文件名。归档和密钥必须放在安装与数据目录之外，由 root 专有，不能覆盖已有文件。恢复时请直接指定这两个普通文件，不要使用符号链接、硬链接或命名管道。丢失密钥将无法解密。归档有单次加密大小上限，请按实例增长提前演练并预留明文暂存空间。

请在架构相同、使用**同一构建版本**的环境中演练恢复，选择独立的空目录作为目标。原实例必须保持停机。先比对原安装包的校验值和源码提交。目标的上级目录必须已存在，目标本身不能是挂载点。只有 `restore` 返回 `verified_stopped` 后，才能启动恢复出的副本。请将 `DIGEST` 换成备份时记录的密文 SHA-256。

```sh
sudo ./lyfk instance restore --data /var/lib/lyraflock-restored \
  --archive /var/backups/lyraflock-data/site.enc --key-file /var/backups/lyraflock-keys/site.key \
  --sha256 DIGEST
sudo ./lyfk instance start --data /var/lib/lyraflock-restored
sudo ./lyfk instance status --data /var/lib/lyraflock-restored
```

`verified_stopped` 表示恢复成功，副本尚未启动。副本沿用原实例的端口、证书和服务身份，两个实例不能同时启动。重新开放访问前，请检查账号、授权和已撤销的权限、历史任务、附件以及已删除内容的状态。备份之后发生的变化需要另行处理。

如果备份损坏、校验值或版本不符，或者目标目录不为空，请保留原始数据，不要绕过校验。预发布版不支持从旧版本升级。

## 随包许可

项目许可见根目录 `LICENSE`，随包组件及许可位置见 `DEPENDENCIES.txt`。前端许可汇总在 `site/assets/dependency-licenses.txt`。表格预览还使用 SheetJS CE（`xlsx`，Apache-2.0）。其原件署名为 `Copyright (C) 2012-present   SheetJS LLC`，脚本文件头为 `xlsx.js (C) 2013-present SheetJS -- http://sheetjs.com`。

前端的 DOMPurify 按 Apache-2.0 分发，JSZip 按 MIT 分发。数据库访问使用 Psycopg、Psycopg Binary 和 Psycopg Pool，三者均采用 LGPL-3.0-only。二进制驱动还使用 libxcrypt（LGPL 第 2.1 版或更高）和 libkeyutils（LGPL 第 2 版或更高）。

如需修改这些库或调试修改，请保留原包，使用同版完整源码、对应的库源码及构建材料，在独立目录重建。安装和启动会核对文件摘要。新构建使用空数据目录，不能直接接管旧实例或恢复其他构建的备份。

随 Pillow 提供的图像处理库使用了 FreeType 和 Independent JPEG Group 的工作成果。

> This software is based in part on the work of the FreeType Team.
> This software is based in part on the work of the Independent JPEG Group.

收到单独的第三方许可补件时，请和原始归档一同保管，勿放入安装目录。安装器会拒绝清单以外的文件。

## English quick start

Use a verified Linux amd64 workbench archive on a fresh Ubuntu 24.04 host with systemd, util-linux, OpenSSL, sudo and a free loopback port. It includes the UI, Python and PostgreSQL. No GPU, Docker, Node.js or model weights are required on the application host.

1. Check the archive SHA-256 against a trusted copy. Follow the extraction commands above in a new root-owned directory. Keep the installation and the empty data directory separate.
2. In `/opt/lyraflock`, run `sudo ./lyfk instance check`, then `sudo ./lyfk instance init`. Set a private passphrase of 15–256 characters. Run `sudo ./lyfk instance status` and check that both HTTP probes return 200.
3. Compare the browser certificate fingerprint with `certificate_sha256` from your trusted terminal. Sign in as `admin` at `https://127.0.0.1:8443`. For remote access use an authorized SSH tunnel. Keep the listener private.

Accounts work without inference. For chat, use one of the model examples above with the actual model ID. Point the client only to an approved service. Prompts and authorized context are sent to that service. Use HTTPS for remote endpoints and pin a single IP with `--address` for DNS names. Declare tool support only after testing it. Run the explicit text check in the admin UI, then send a short message and reopen the conversation.

Use `instance diagnose` to inspect service and storage status. After a reboot, run `instance start`. Stop writers and the instance before an encrypted backup. Keep the key separate and restore only to an empty location with the exact same build. Check access revocations and deletions before serving users. Managed knowledge and network-facing installations require separate provisioning.
