<!-- document-lifecycle: frozen -->

# 知识库合同入口

本目录保存知识库当前合同。合同负责稳定规则、机器绑定与阅读路径；运行能力由当前实现、配置和对应环境证据共同确认。读者应先理解职责和业务顺序，再进入专题文档。

安装网络由实例资源 schema `3` 的完整计划绑定，查询附件同用 schema `3`。合同版本由
[发布身份](../../../release/current.json) 选择并与候选锁一致；安装投影、密封任务和数据库 HBA
共同核对计划，具体规则见[交付与运维](specifications/delivery_and_operations.md#53-允许的网络和连接)。

## 先确定规则所属边界

知识空间是唯一长期隔离对象，机器引用为 `space_ref`。公共共享与组织私有是受众属性，
个人私密资料通过同一空间内的材料规则限定账号，不另建个人数据库或检索集合。
本条消息只使用服务端授权确定的单一空间；选文件进一步收窄资料，切换空间时隔离旧空间派生回答。
默认范围、选择规则和上下文处理见[架构与选型](architecture_and_selection.md#2-空间与数据归属)，
权利、分类与公共分享条件见[治理规范](specifications/governance.md)。

资料流转为“接受不可变包 → 安全处理 → 管理员确认发布范围 → 隔离构建、核验与启用”。
首次确认固定空间发布策略，默认后台自动接续；空间开启二次确认时在候选就绪后再次确认启用。
组织私有空间的资料用于内部参考与问答。空间使用规则一次配置真实依据、范围和有效期，后续发布默认采用；
使用确认提交前可调整规则或补充资料版本的例外，无需逐份重复填报用途。规则缺失或无效的版本可补齐实际条件或暂不纳入，
公共分享、资料访问和到期撤销仍各自执行原规则，详见[治理规范](specifications/governance.md)。
待确认使用条件的私有资料仅用于受限分析与预览。确认发布后，后台逐批保存所采用规则或例外的使用确认；
也可在使用条件页独立应用规则。已确认版本的条件不随空间规则编辑改写，即使该版本尚未启用。
构建 `ready` 表示完整性校验和条件采用完成；启用事务将候选设为该空间唯一活动版本，
发布流程核对操作终态与活动版本收录的资料一致后才显示已发布。
解析器不判断版权或签发授权，迟到或失败构建不能改写活动版本。
具体状态与命令见[控制面](specifications/control_plane.md#knowledge-version-and-build)，
资料包、网络隔离和处理协议见[导入与构建](specifications/import_and_build.md#controlled-immutable-import)。

查询先读取元数据，核对全部关联对象与材料访问权后再读正文。交付回答、引用或历史记录时，服务重新核验授权。
撤权立即阻断读取。永久清理按原来源执行，完成情况以清理记录为准。详见[查询与回答](specifications/query_and_answers.md)。

开发评测绑定封存版本，分别检查规划、检索与访问、给定证据生成及端到端效果，复用实际查询、生成核验和提交前授权逻辑。
构建与正式启用各有独立条件，评测样本、结论和校准阈值只用于评测。详见[评测规范](specifications/evaluation.md)。

## 运行条件与证据

本目录定义运行合同。运行依赖、Compose、数据库和外部数据由部署环境提供，运行结果以相应环境的实测记录为准。
隔离验证使用任务临时根，日常工作台单独配置数据根，资产使用独立持久根。部署映射与安装身份见[交付规范](specifications/delivery_and_operations.md)。
正式加密卷、异机故障域和生产恢复目标各自在相应环境验收。

生产恢复的异机目标、备份、隔离恢复与 RPO/RTO 条件统一见[恢复规范](specifications/recovery.md#backup-restore-and-recovery)。
`RECOVERY-OFFHOST-01` 限制生产恢复达标声明，不充当聊天或版本启用的评测开关。
代码、制品、环境、评测和部署证据保存在合同目录外，可接受证据绑定 `version_manifest_digest`
与同一合同的 `candidate_lock_digest`；现场结果不回写为合同规则或组件选择。

## 文件与目录边界

```text
contract/
├── README.md
├── architecture_and_selection.md
├── candidate-lock.json
├── SHA256SUMS.txt
└── specifications/
    ├── README.md
    ├── governance.md
    ├── control_plane.md
    ├── import_and_build.md
    ├── query_and_answers.md
    ├── evaluation.md
    ├── delivery_and_operations.md
    └── recovery.md
```

| 文件                                        | 唯一职责                                             | 不负责                 |
|---------------------------------------------|------------------------------------------------------|------------------------|
| `README.md`                                 | 合同结论、阅读路径、文件固定集合                     | 字段和状态定义         |
| `architecture_and_selection.md`             | 设计因果、总体数据流、唯一组件组合和取舍             | 精确制品摘要和专题字段 |
| `candidate-lock.json`                       | 精确版本、制品摘要、固定参数和门禁                   | 面向读者解释设计       |
| `specifications/README.md`                  | 状态、术语和合同所有者索引                           | 复制专题正文           |
| `specifications/governance.md`              | 权利、分类、资料接受、撤权、删除和业务责任           | 数据库实现和检索算法   |
| `specifications/control_plane.md`           | 知识空间、数据库、命令、知识版本、访问变化和操作状态 | 正文解析和评测指标     |
| `specifications/import_and_build.md`        | 导入包、扫描解析、内容存储、构建交接和内容任务协议   | 查询授权和回答生成     |
| `specifications/query_and_answers.md`       | 材料访问、查询、证据、提交和引用接口                 | 资料权利判断和部署拓扑 |
| `specifications/evaluation.md`              | 样本、评测项目、指标和验收决定                       | 生产状态和网络配置     |
| `specifications/delivery_and_operations.md` | 运行单元、网络、卷、安装和环境证据                   | 新增业务语义           |
| `specifications/recovery.md`                | 备份成员、恢复顺序、防复活和恢复判定                 | 在线查询协议和解析规则 |
| `SHA256SUMS.txt`                            | 合同内容文件的递归 SHA-256                           | 业务规则定义           |

`specifications/` 只保留一个索引和七个专题文档。实现检查器与测试分别进入 `scripts/docs/knowledge_base/` 和 `tests/.../knowledge_base/`，不能成为新的设计所有者。

## 阅读路径

- 理解整体设计：本页 → [架构与选型](architecture_and_selection.md) → [治理规范](specifications/governance.md)。
- 定位实现约束：先查[合同索引](specifications/README.md)，再按职责进入对应专题。
- 数据库或管理命令：[控制面规范](specifications/control_plane.md)。
- 导入、扫描解析或构建交接：[导入与构建](specifications/import_and_build.md)。
- 查询、材料访问、回答提交或引用：[查询与回答](specifications/query_and_answers.md)。
- 评测与质量判断：[评测规范](specifications/evaluation.md)。
- 部署、运行资源和环境证据：[交付规范](specifications/delivery_and_operations.md)。
- 备份、防复活和恢复判定：[恢复规范](specifications/recovery.md)。
- 精确版本、文件摘要或环境门禁：[`candidate-lock.json`](candidate-lock.json)。

发生歧义时，以[合同所有者索引](specifications/README.md#合同所有者注册表)指向的章节为准；非所有者文档只能解释原因并链接。

## 文档状态与维护规则

`document-lifecycle: frozen` 表示同一发布提交内的合同不由通用生成器改写，不表示禁止维护当前合同，
也不代表服务已经上线。条款状态的含义只在[合同索引](specifications/README.md#文档状态固定集合)维护；
状态按适用范围解释，不记录工作树或环境的完成进度。

调整规则时从对应所有者同步机器定义、实现、直接调用方和说明，不新增旁路规则，
也不能只改状态文字宣称验收通过。

合同目录固定十二个文件：十个 Markdown 与 `candidate-lock.json` 是十一个摘要输入，`SHA256SUMS.txt` 是生成物。发布身份版本必须与候选锁内部版本一致；清单只证明固定合同内部文件完整性，不承担历史登记职责。合同正文或机器锁变化时同步生成摘要清单；历史内容由 Git 保存，不新增物理版本副本、勘误文件或旁路专题。

环境、评测和部署证据只能在合同目录外保存，并同时绑定 `version_manifest_digest` 和 `candidate_lock_digest`。
