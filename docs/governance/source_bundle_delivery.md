<a id="精确源码与离线-bundle-交付"></a>

# 如何确认源码版本并用 Git bundle 离线交付

部署控制面会从可信的 Git 工作树中记录完整提交标识、提交时间、受版本控制的文件清单和内容摘要。可以直接使用经过验证的
独立工作树。如果需要在离线环境间传递源码，请按下文制作和使用 Git bundle。准备好源码后，还需单独执行实例发布操作。

## 源码身份与验证范围

选择已审定的完整 40 位目标提交，并核对其验证证据。控制面的
`deploy.control_plane.planning.source_snapshot` 实际检查以下条件：

- 源码根是 root 控制的绝对路径，工作树没有已跟踪或未跟踪改动。
- Git 能读取完整提交 SHA、带时区的提交时间和全部跟踪路径。
- 实际 Git 工作树与指定源码根相同。Git 元数据、外部配置引用及对象库均须 root 独占且无符号链接；
  条件 include 的引用也在此范围内，缺失 include 的现存父目录须受信。受信 gitfile、gitdir 与
  commondir 组成的 linked worktree 可用。
- 源码根及跟踪项的父目录不可被组或其他用户写入；外部父链由 root 独占，或使用 root 持有且带 sticky bit 的共享目录。
- 跟踪项是 root 独占、无符号链接、单链接的普通文件，且不占用控制器保留的生成路径。
- 读取文件形成摘要后，提交身份、时间和跟踪文件集合保持一致。

控制面按实际提交及跟踪文件的内容识别发布。交付时使用 detached checkout 固定所选提交，并保留上述 Git 元数据和文件。分支、PR 状态、合并提交类型和完整历史均非发布身份的输入。单独解压工作树文件会缺少必需的 Git 元数据。

验证按[测试说明](../../tests/README.md#本地完整准出及证据)记录已验证基线、最终提交、差异与复用范围。
已有完整回归后，局部修复按影响面补充验证；合并后核对实际树和合并差异，涉及运行或平台边界时扩大
对应验证范围。记录实际执行的提交和结果，不能把基线通过结果改写成最终提交重新执行了完整回归。

## 离线 bundle 制备

需要让空 Git 仓库独立取得源码时，从包含目标完整历史的干净检出生成自包含 bundle。此制包方法要求
制包仓库不是 shallow，且 bundle 不依赖接收端已有对象。以下文件应写到仓库外的新建私密目录：

```bash
set -eu
umask 077
read -r -p '已审定的完整提交 SHA：' SOURCE_COMMIT
read -r -p '仓库外新 bundle 文件绝对路径：' SOURCE_BUNDLE
test "$(git rev-parse HEAD)" = "$SOURCE_COMMIT"
test -z "$(git status --porcelain)"
test "$(git rev-parse --is-shallow-repository)" = false
test ! -e "$SOURCE_BUNDLE"
git bundle create "$SOURCE_BUNDLE" HEAD
git bundle verify "$SOURCE_BUNDLE"
test "$(git bundle list-heads "$SOURCE_BUNDLE" HEAD | awk '{print $1}')" = "$SOURCE_COMMIT"
sha256sum "$SOURCE_BUNDLE"
```

`HEAD` 是 bundle 导出的正向引用；完整 SHA 用于前后核对。记录文件 SHA-256，并通过受控传输渠道送达
目标宿主的 root-only 暂存目录。固定主机指纹、传输凭据与目标路径由运维方提供，秘密材料不进入仓库。

## 目标宿主材料化

1. 比较收到的 bundle 的完整 SHA-256，并将其权限设为 `0600`。
2. 在独立的新建 bare 验证仓库执行 `git -C <verify-repository> bundle verify <bundle>`，再确认
   `git bundle list-heads <bundle> HEAD` 等于目标完整提交。空仓库验证同时证明 bundle 无缺失前置对象。
3. 在受信 staging 根选择新的 `<commit>.partial` 目录，从 bundle 执行 `git clone --no-hardlinks`，
   再 detached checkout 目标提交。已有同名残留须先核对归属，不覆盖。
4. 核对 HEAD、干净工作树、全部跟踪文件和上述所有权条件；使用精确 managed Python 验证宿主入口的
   标准库导入。bundle 的 `origin` 指向暂存文件，可在克隆完成后移除。
5. 在同一文件系统将 `.partial` 原子改名为正式 staging 目录，再核对提交、干净状态和所有权。
   成功后按已登记的精确路径清理本次 bundle 和验证仓库。

限制性 checkout umask 只控制宿主材料权限；镜像内源码、配置和入口的可读性由 Dockerfile 规范化。
staging 失败时保留活动 release 和现网容器；失败目录按本次登记路径核对处理。

## 发布与保留

材料化成功后，按[部署运维手册](../../deploy/OPERATIONS.md#发布流程)运行 candidate 与 promote。
候选构建、生产资格核验、备份、TLS 与鉴权边界仍使用实际实例证据。最终报告记录源码完整提交、plan/run、
不可用时长、备份引用或关闭状态、doctor、两版资产及专用缓存结果。

外部 bundle 和 staging 工作树由运维方按精确提交保留与清理；部署控制面管理其自身发布快照和登记资产。
