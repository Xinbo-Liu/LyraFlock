# 从源码制备单机包

本文介绍怎样从源码构建 Linux 单机包。已经拿到可信安装包的用户可直接按[安装指南](../../deploy/quickstart.md)操作，试用的主机无需准备编译工具或下载依赖。

构建完成后，先确认拿到的是预期的安装包，再在空白环境中安装，登录管理员账号。随后换用普通账号完成[首次任务](../../deploy/quickstart.md#确认智能体可以执行任务)。请分别记录文本服务、附件和协作等功能的测试结果，并注明哪些功能没有启用。

## 锁定输入

在 Linux amd64 上打开干净的 Git 工作树。用 `git rev-parse HEAD` 记录提交，并确认 `git status --porcelain` 没有输出。[源码归档](../../release/README.md#源码与单机交付)、前端构建产物和运行包必须来自同一提交。请保留签名，或通过独立的可信渠道确认并保存各项文件的校验值。

- 按[发布身份](../../release/current.json)的 `toolchain_versions` 准备 Python、uv、Node.js 和 npm。使用 C 编译器、make、bison、flex、m4 和 Linux 头文件，备齐 OpenSSL、zlib、libffi、bzip2、lzma、uuid、ncurses、readline 和 SQLite 等开发库。按目标主机的系统库基线构建。
- `$inputs/archives/` 存放[供应链锁文件](../../release/supply-chain.lock.json)中 `tool_archives` 的 `cpython`、`postgresql`、`uv`、`uv-build` 四项 Linux amd64 原件。按各项的 `url` 取材，保留 `filename`，核对 `size` 和 `sha256`。不要把解包后的工具当作原件。
- `$inputs/wheels/` 存放 [uv.lock](../../uv.lock) 对应的 Python 3.12 Linux amd64 运行依赖 wheel。使用获准的来源或已有缓存，保留每个文件的哈希。开发环境和 npm 缓存另行准备。安装包构建只读取已准备好的材料。

## 构建

在仓库根目录设置绝对路径，输入、输出和源码彼此分开。下例假设依赖已经备齐。需要整理运行依赖时可在受信的同平台构建机执行 `uv export --locked --no-emit-project --no-dev`，保留导出的哈希。只取匹配目标平台的二进制 wheel。

```sh
inputs=/srv/lyraflock/build-inputs
output=/srv/lyraflock/artifacts/lyraflock-linux-amd64.tar.gz
uv sync --locked --no-editable
(
  cd frontend &&
  npm ci --offline --ignore-scripts --no-audit --no-fund &&
  npm run build
)
uv run --offline --no-sync python -B -m scripts.release.standard_package \
  --source-root "$PWD" --asset-root "$inputs" --runtime-mode workbench \
  --frontend-artifact "$PWD/frontend/dist" --output "$output"
sha256sum "$output"
```

每一步都应成功后再继续。离线 npm 安装要求当前锁文件所需的缓存均已备齐。前端构建会检查 API 类型和 TypeScript，生成静态清单及依赖许可。使用项目验收输出目录时，将上面的 `frontend/dist` 改为实际包含 `frontend-build-manifest.json` 的目录。

打包器检查提交与静态文件，离线构建 CPython、PostgreSQL 和项目 wheel，再从本地 wheel 按哈希安装运行依赖。缺失原件、额外修改或目标已存在时停止。不要向空白项目目录复制其他版本的预编译文件来绕过检查。

## 替换依赖与重新构建

安装器核对包内每个文件，启动和恢复还核对构建提交。要使用自己修改的兼容库，请从独立源码检出开始，保留原件和原实例。以下是重新构建需要满足的条件。

1. **准备对应源码。** 核对 [Psycopg](https://github.com/psycopg/psycopg) 各发行包的实际版本。`psycopg` 和 `psycopg-pool` 分别核对自己的源码包。构建 `psycopg-binary` 还需要同版 `psycopg_c/`、`tools/ci/copy_to_binary.py`、Linux 构建脚本、依赖源码及补丁。核对 wheel 自带的 `.libs/`、`RECORD` 和软件物料清单。为 libxcrypt 保留兼容库构建选项，为 libkeyutils 保留对应源码包及打包规则。
2. **制作替代件。** 在独立环境重建目标库及受影响的 wheel。核对 Python 版本、CPU 架构、二进制接口和动态依赖。确认应用实际加载修改版，再将其作为独立依赖来源锁定。核对 `uv.lock` 中的来源与摘要，确保离线导出的要求能从 `$inputs/wheels/` 选中该文件。单独放入一个同名文件不会更新锁定结果。
3. **生成独立构建。** 将修改和锁定结果保存在自己的本地提交，从同一干净检出按上文重建前端与单机包。核对新清单、外部描述和摘要。仅在空目录验证初始化、启动与数据库访问，再验证该构建自己的备份与恢复。不要改写原包清单、跳过校验或复用原实例。

**以 Linux amd64 的替代 wheel 为例**　从独立源码根目录运行。先按 [Python 简单索引规范](https://packaging.python.org/en/latest/specifications/simple-repository-api/)在同级 `library-index/` 建立本地索引，只收录需要重建的组件。每个规范化包名目录中的 `index.html` 以相对链接指向 wheel，并在链接末尾写入 `#sha256=` 和实际摘要。解析其他依赖需要可用的包索引或缓存。下面以替换全部三个 Psycopg 包为例。

```sh
uv lock --index ../library-index --no-build \
  --upgrade-package psycopg --upgrade-package psycopg-binary --upgrade-package psycopg-pool
uv export --locked --no-emit-project --no-dev
```

检查锁文件差异与导出结果，只保留预期变更。核实替代 wheel 的摘要确实出现在导出结果中，移除构建输入里的同版本旧件。索引若只含一个平台的文件，该锁定结果也仅用于对应平台。

再分发时，随附[许可和声明](../../THIRD_PARTY_NOTICES.md)、适用的 GPL 与 LGPL 正文、对应源码、修改说明及重新组合所需的应用代码和构建材料。分发条款应允许用户修改库，并为调试这些修改进行逆向工程。按 [LGPL 第 3 版第 4 节](https://spdx.org/licenses/LGPL-3.0-only.html)、[LGPL 第 2.1 版第 6 节](https://spdx.org/licenses/LGPL-2.1-only.html)及 [GPL 第 3 版第 6 节](https://spdx.org/licenses/GPL-3.0-only.html)核对用户修改、调试与重新链接的条件。动态加载成功只证明库可以加载，完整替换流程还须在交付构建上验证。

## 核对交付

打包器会把 `.tar.gz` 后缀换成 `.json` 写出独立描述。核对 `schema` 为 `lyraflockWorkbenchPackage/v1`，`source_commit` 等于构建提交，`archive`、`size_bytes`、`sha256` 与归档一致。核对解压后 `manifest.json` 的摘要与 `manifest_sha256`，再查内部 `commit`、`version` 与 `files`。安装目录不可混入外部描述或摘要文件。

重新解压到另一台干净主机，按[单机手册](../../deploy/quickstart.md)完成首次登录、首答和备份恢复。在 `DEPENDENCIES.txt` 列出的位置核对许可证。归档不包含模型、实例账号和密钥。构建工具链或环境变化时，应重新核对新文件的摘要。

受管镜像、外部服务和知识部署有各自的制品与验收要求。本命令仅生成单机包，不制作镜像或发起发布。
