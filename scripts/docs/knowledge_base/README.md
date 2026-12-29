# 知识库合同治理脚本

这里的脚本检查已冻结的知识库规范，包括文件范围是否安全、程序读取的数据结构是否正确、跨文件引用是否有效，以及每项规则由哪份文档维护。程序只从 `docs/knowledge_base/contract/candidate-lock.json` 读取已批准的参数值。规范文件的字节摘要统一生成到 `docs/knowledge_base/contract/SHA256SUMS.txt`。

规范版本必须符合版本号格式，并与发布清单一致。各版本沿用相同的命名规则。检查生成服务时，程序根据候选声明中稳定的 `adapter_ref` 选择已登记的校验器。找不到对应校验器时，检查失败。
命名规则和校验器登记只用于检查规范。运行时使用的配置由各自的启动程序管理。如需引用构建产物的摘要、状态表或定义规则的原文，请以规范中的对应文件为准。

唯一合同入口是 `scripts.docs.knowledge_base.check_contracts`：它始终校验
`docs/knowledge_base/contract/`，并要求发布身份版本与候选锁内部版本一致。唯一摘要入口是
`scripts.docs.knowledge_base.sync_checksums`；`--check` 只读验证固定清单，`--write` 只对固定合同执行
CAS 同步与写后复核。两个命令均以发布身份确定固定合同，不接受物理版本选择参数。

## 检查执行与隔离

### JSON 值与机器关系

候选 JSON 在唯一解码入口拒绝非有限数、浮点溢出、孤立 Unicode 代理项、重复键和 BOM；
整数与有限小数保持原类型，解析器的整数转换及嵌套限制统一报告合同错误。展示字节编码入口
同样禁止产出非有限数或不可编码 Unicode。合法对象成员顺序、中文与有限浮点参数不被改写。
JSON 遍历按文档顺序返回原节点对象及 RFC 6901 指针。原生字符串叶子直接产出，其他类型及
子类递归遍历；节点在访问时读取，不预先复制容器内容。

固定 JSON 规则统一使用递归且类型敏感的比较器；布尔值、整数和浮点数即使 Python 数值比较相等，
也不能互相替代。生成网关与模型适配器只转换其只读规则映射的外层视图，不另建浅层比较实现。
网络关系从候选登记推导：知识库网络和已有应用网络完整分区、子网互不重叠，服务地址与成员表
双向一致。任务附加网计入声明；已有应用网络的外部成员由应用自身负责，不通过写死服务名豁免。

### 文档结构与引用

合同检查读取当前输入，按字段闭集、命令参数、所有者登记和机器绑定验证一致性。
文档检查覆盖有效链接、引用目标和中文表达；具体字段类型、权限与状态约束由对应的合同和行为验证负责。
机器关系先由各职责模块校验，文档投影再从已验证的任务、凭据及配置登记读取应说明的事实，
不另设配置叶名称或物理路径名单。所需文档缺失时明确报错，不因无关文档缺席跳过现有说明的检查。
所有者章节中的机器引用和登记表按 Markdown 结构解析；代码块、HTML 注释和历史引文中的样例不参与登记，
也不能补足缺失的当前说明。链接按所在文档解析，空路径引用本页锚点。行内代码可用
`#/…` 或 `candidate-lock.json#/…` 简写包根候选指针。表格按原始行核对列数，保留空列及转义竖线。
表头的中文名称和结果列的中文说明取自单元格中读者可见的文字。
章节锚点按已解析的标题文字生成，支持引用式链接、缩进和 Setext 标题，重名时取下一个空闲数字后缀。
图片描述只作为替代文字。显式锚点取自实际 HTML 标签，文档状态表须位于登记章节。
错误位置使用原片段坐标；多行行内规范化或 HTML 删除改变换行时报告源块范围。
正文可以分段或重复引用对象，实际入口绑定和模块归属必须与声明一致。

### 单次校验与缓存边界

节点缓存按完整内容区分；声明正文与任意片段各保留最近 16 份输入，短表头和章节片段不会挤掉
后续独立校验仍可复用的完整正文。
单次合同或候选关系校验保留其输入正文的只读语法树，临时章节片段不会挤出本次正文；嵌套校验结束或失败
均恢复外层解析范围。可见链接和章节位置按完整正文有限复用，正文变化重新解析。
已核对原始行列的表格结果也只保留最近 16 份完整正文及诊断路径组合，单元格变化会重新拆分和校验，
非法表格不保存结果，各文件仍使用自己的诊断位置。
候选指针文本按完整正文和相对路径最多保留 16 份解析；目标可达性仍在每次调用中解析当前候选对象，
移动文档、修改正文或删除候选目标后，下一次校验使用新的路径、正文和候选对象。
历史引文中的实际链接仍需检查可达性；文件身份与完整合同校验结论不缓存，快照前后仍核验未变。
候选制品的摘要、版本及 wheel 格式规则共用单次遍历得到的对象节点与原始指针，按校验器调用顺序执行；
节点只在单次调用内保留，下一次验证重新遍历，新增或修改的深层字段仍完整检查。
候选引用校验在解析全部指针时收集当前对象，供注册引用和 owner 规则依次复用；遇到错误时按规则
执行顺序报告。列表内对象及转义路径完整覆盖，跨调用不保留节点、引用裁决或 owner 结论。

合同检查证明静态声明的一致性，不证明运行能力或部署状态。耗时与回归证据保存到仓库外的验证目录，
不写入合同正文或候选锁。

## 模块边界

| 子包         | 负责                                                                                 | 不负责                                     |
|--------------|--------------------------------------------------------------------------------------|--------------------------------------------|
| `schema/`    | 严格 JSON、摘要、URL、稳定键和 RFC 6901 等通用原语                                   | 候选批准值、策略语义                       |
| `candidate/` | 候选结构、制品格式、策略绑定、本机命令、内部自动化、传输、备份恢复、所有者映射与术语 | 数据库表、部署步骤、恢复流程和测试夹具正文 |
| `documents/` | 固定合同安全读取、摘要清单、CAS 写入、Markdown 链接/表格、合同所有者登记             | 定义业务合同或复制候选字段                 |

`schema/` 提供通用原语，`documents.markdown_syntax` 提供 Markdown 结构解析，供候选关系检查复用。
`candidate/` 校验机器结构与关系，`documents.markdown` 组织候选校验和文档一致性检查；合同检查与
摘要同步由各自 CLI 调用。子包初始化模块只写中文职责说明，不导入实现。
新增检查应按失败根因归入现有模块；只有
出现可独立描述、可独立测试且不依赖某个 policy 名的新算法时，才允许扩展模块或子包。

本包测试位于 `tests/unit/knowledge_base/`：`current_contract/` 验收当前真实合同及其最小变异，
`schema/` 与 `documents/` 验证版本中立治理算法。运行能力和宿主测试的归属见
[知识库测试说明](../../../tests/unit/knowledge_base/README.md)，不由文档治理包规定另一套目录。
测试不保存整份候选副本、候选摘要钉扎、批准值列表或历史版本目录。
实际文件清单由下方职责导航从 Git candidate 动态生成；手写区只说明职责边界，不维护第二份文件列表。

命令挂载配置按结构读取：直接配置本身是权限叶节点；带 `intent_bindings` 的配置是非空、
单层的意图容器，只能保存选择器元数据。连接、文件 Secret、挂载和外部凭据权限属于叶节点，
容器不得混写权限，叶节点不得继续嵌套意图绑定。配置与意图名称由候选登记对象动态遍历。

命令连接权限从候选中已有的服务组件、网络流量登记和文件 Secret 绑定共同核对。
服务级权限先证明真实来源、目标、协议及端口与对应职责相符，再校验每个挂载叶节点的权限
属于服务级授权；连接代码和 Secret 名称本身不授予权限。
命令与目标服务必须具有当前校验上下文可证明的公共网络挂接，其他子任务专属地址不得并入授权。
外部命令只取得登记的单文件请求及控制凭据，观察和状态变更均不得额外挂载正文目录或可写目录。
迁移凭据只属于文件 Secret 注册表所指向的唯一迁移叶节点，其他命令不能继承服务级的迁移权限。
Qdrant 控制服务必须引用自身登记的一次性任务对象，使实际部署配置与任务结果校验使用同一份任务定义。
每个任务结果配置的唯一引用必须位于对应部署服务实际解析的运行配置对象；同名影子对象不能代替运行任务完成结果绑定。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[candidate/](candidate)**
  - [\_\_init\_\_.py](candidate/__init__.py) — 候选锁结构、制品身份、引用与关系算法。
  - [access\_change\_contracts.py](candidate/access_change_contracts.py) — 校验异机访问变化记录、发布顺序与独立回读边界。
  - [access\_policy\_contracts.py](candidate/access_policy_contracts.py) — 校验知识空间、材料访问与构建写入凭据的运行约束。
  - [application\_boundary\_contracts.py](candidate/application_boundary_contracts.py) — 校验任务执行、知识读取与结果归属的安全边界，不规定模型的语义调用顺序。
  - [application\_boundary\_projection.py](candidate/application_boundary_projection.py) — 核对正式说明引用实际 native runtime 与知识端口，不用关键词判定回答语义。
  - [application\_relations.py](candidate/application_relations.py) — 校验任务结果读取授权和 PostgreSQL 永久清理，不编码回答模板或语义结束规则。
  - [artifacts.py](candidate/artifacts.py) — 校验第三方制品、模型文件与来源身份的通用格式。
  - [backup\_inventory\_contracts.py](candidate/backup_inventory_contracts.py) — 校验全局备份清单字段、制品位置和快照封闭顺序。
  - [backup\_restore\_contracts.py](candidate/backup_restore_contracts.py) — 校验备份与隔离恢复一次性任务所需的网络、卷和任务结果记录。
  - [backup\_schedule\_contracts.py](candidate/backup_schedule_contracts.py) — 校验备份调度命令到既有一次性任务的确定路由。
  - [control\_projection.py](candidate/control_projection.py) — 校验控制面必要命令与候选锁的人类意图边界一致。
  - [entrypoint\_layout.py](candidate/entrypoint_layout.py) — 把候选机器入口绑定到唯一知识库源码根和职责目录。
  - [entrypoint\_projection.py](candidate/entrypoint_projection.py) — 校验本地知识库机器入口与交付源码职责一致。
  - [gate\_contracts.py](candidate/gate_contracts.py) — 校验门禁证据结构、执行入口声明和必须同时满足的条件。
  - [generation\_contracts.py](candidate/generation_contracts.py) — 核对任务模型的唯一端口、配置及资源策略来源，不规定模型的语义调用顺序。
  - [implementation\_contracts.py](candidate/implementation_contracts.py) — 校验评测、命令任务与部署声明之间的结构和引用关系。
  - [infrastructure\_contracts.py](candidate/infrastructure_contracts.py) — 校验删除范围映射与项目镜像构建输入的内部关系。
  - [internal\_transport.py](candidate/internal_transport.py) — 校验单宿主内部传输与数据库、检索服务认证边界。
  - [loader.py](candidate/loader.py) — 读取候选锁字节并建立无重复键的稳定内存对象。
  - [local\_command\_access.py](candidate/local_command_access.py) — 校验本机命令启动边界、规范请求与操作者身份注入。
  - [operational\_bindings.py](candidate/operational_bindings.py) — 校验公开接口、显存、备份网络与当前成员访问快照的运行绑定。
  - [owner\_machine\_projection.py](candidate/owner_machine_projection.py) — 校验关键机器合同与职责文档引用的一致性。
  - [policy\_bindings.py](candidate/policy_bindings.py) — 核对中立生成合同、公共空间与开发策略的跨对象关系。
  - [recovery\_identity\_contracts.py](candidate/recovery_identity_contracts.py) — 校验异机仓库身份、权限码与冷启动 Secret 的唯一关系。
  - [references.py](candidate/references.py) — 完整覆盖候选锁内部引用、所有权引用与门禁关系。
  - [relations.py](candidate/relations.py) — 验证候选锁的检索、网络、存储与开发评测关系。
  - [review\_relations.py](candidate/review_relations.py) — 校验评测与部署关系，并核对职责文档中的组件、绑定和引用。
  - [secret\_files.py](candidate/secret_files.py) — 校验文件 Secret 注册表与服务、数据库角色和一次性令牌的关系。
  - [structure.py](candidate/structure.py) — 校验候选锁顶层、稳定注册表、所有权和生命周期状态固定集合。
  - [task\_receipts.py](candidate/task_receipts.py) — 校验当前一次性任务结果结构、独立核验和任务引用闭包。
  - [validator.py](candidate/validator.py) — 依次校验候选锁的结构、版本、制品、策略、关系和所有权引用。
  - [version\_baseline.py](candidate/version_baseline.py) — 校验知识合同基线的只读来源、解析身份及各入口的消费边界。
- **[documents/](documents)**
  - [\_\_init\_\_.py](documents/__init__.py) — 知识库固定合同安全完整性、Markdown 链接与 owner 注册表检查。
  - [checksum\_manifest.py](documents/checksum_manifest.py) — 解析、验证和渲染知识库 SHA-256 清单的纯函数。
  - [checksum\_writer.py](documents/checksum_writer.py) — 发布固定知识库合同的 SHA-256 清单，并执行 CAS 写后复核与失败回滚。
  - [filesystem\_snapshot.py](documents/filesystem_snapshot.py) — 安全读取固定知识库合同目录与发布身份。
  - [markdown.py](documents/markdown.py) — 校验知识库 Markdown 的链接、表格、标题间距和所有权。
  - [markdown\_syntax.py](documents/markdown_syntax.py) — 按 Markdown 结构解析合同中的当前引用、表格、链接与锚点。
  - [owner\_registry.py](documents/owner_registry.py) — 解析合同 owner 注册表并建立所有者锚点索引。
  - [paths.py](documents/paths.py) — 定义文档检查器使用的稳定包内路径；不保存正文或候选值。
- **[schema/](schema)**
  - [\_\_init\_\_.py](schema/__init__.py) — 知识库检查器的通用类型原语；不保存任何候选批准值。
  - [primitives.py](schema/primitives.py) — 提供知识库治理检查器的通用数据类型与无业务常量算法。
- [\_\_init\_\_.py](__init__.py) — 知识库文档合同检查与摘要同步专属包；CLI 必须从各自入口显式启动。
- [check\_contracts.py](check_contracts.py) — 知识库合同只读检查的唯一命令入口。
- [sync\_checksums.py](sync_checksums.py) — 检查或同步固定知识库合同的递归摘要。
- [sync\_embedding.py](sync_embedding.py) — 同步嵌入运行配置。候选与分词器均通过校验后才发布配套配置。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
