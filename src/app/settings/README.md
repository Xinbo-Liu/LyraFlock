# Settings 运行配置

本模块定义运行配置字段及其对应的环境变量，加载 Secret 文件，检查字段之间的约束，并为诊断和服务组装提供
相应的元数据和只读配置视图。应用通过统一的 [`app.settings.config`](config.py) 接口导入 `Settings`、
`load_runtime_settings_snapshot` 以及通用配置视图。业务插件通过 `plugin_configuration_file` 指定由实例管理的配置文件。
每个插件分别定义和校验自己的专用配置字段。
`models.py` 用于定义配置模型。其他模块读取配置时，请使用上面的统一接口。

## 阅读路径

| 问题                         | 入口                                                                  |
|------------------------------|-----------------------------------------------------------------------|
| 查询配置键、默认值与约束     | [生成配置参考](../../../docs/governance/configuration_reference.md)。 |
| 理解环境如何变成唯一配置快照 | 下文[加载过程与输出](#加载过程与输出)，以及 [loader.py](loader.py)。  |
| 修改字段或投影，确定验证范围 | 下文[目录分工](#目录分工)与[修改影响与验证](#修改影响与验证)。        |

## 加载过程与输出

1. `start.py` 把当前进程环境和冻结的绝对应用根交给 `load_runtime_settings_snapshot`。
2. `loader.py` 拒绝未知 `LYRAFLOCK_AI_*` 键、明文与 `_FILE` 冲突、非法 Secret 文件及来源漂移，
   再构造唯一 `Settings`。
3. `models.py` 与 `sections/` 完成字段类型、范围和值规范化；`invariants.py` 和
   `invariant_view.py` 校验跨字段的启用条件、时间、容量、安全和实现组合。
4. 返回的 `RuntimeSettingsSnapshot` 同时保存不可变 Settings 与每个字段的来源类别；启动器
   的 `--show-config` 隐藏全部 `SECRET_VALUE` 字段，其余值按真实配置展示。
5. `projection.py` 和 `deployment.py` 把同一字段 Schema 投影给模型、插件配置绑定、Compose 预检和
   配置参考生成器，不读取第二套环境值。

`field_metadata.py` 登记各字段的业务分组、输入、投影、激活、部署、值处理和本地路径标记。配置参考 `docs/governance/configuration_reference.md` 从这些元数据生成应用字段表。

## 日期与时间

`calendar.query` 按请求时区或实例显示时区返回当前自然日期和星期。工具从受信时钟读取时间，
不需要市场数据或额外日历文件。

## 目录分工

- `sections/runtime.py`：运行身份、监听和进程行为。
- `sections/conversation_storage.py`：会话窗口、消息治理、数据库职责 Secret、容量与维护。
- `sections/model.py`：日常问答 provider 的中立选择输入。
- `sections/audit.py`：业务审计与受管制品保留。
- `plugin_configuration_file` 登记插件部署声明文件位置；服务端点、部署身份和凭证引用从该文件读取，
  启用状态及可编辑参数由实例持久化策略持有。

## 配置校验与运行资源

- 启动器在创建 Uvicorn 前校验配置。未知键、重复来源、空或不安全的 Secret、非法路径、URL 或实现引用、非有限数值及跨字段矛盾均会阻断启动。失败时禁止回退到 `.env`。
- Settings 校验声明的配置，要求调用方提供明确的路径基准。打开 PostgreSQL、探测网络及创建 provider/adapter 属于运行资源装配阶段。
- `SECRET_VALUE` 字段不得进入配置摘要；Secret 文件引用、上游目标、数据库路径和其他非 Secret 事实原值展示。
- 发布版本、Schema 版本和实现引用选择由 `release/current.json` 及其生成身份负责；本目录只消费。

## 修改影响与验证

字段集合发生变化时，必须同时完成元数据、分组、投影、部署暴露、组合不变量和生成配置参考的闭包，不能只改
`Settings` 类。至少执行：

```powershell
uv run python -B -m pytest -q tests/unit/settings
uv run python -B -m pytest -q tests/unit/composition
uv run python -B -m scripts.docs.sync_configuration_reference --check
uv run python -B -m scripts.release.sync_runtime_configuration_deployment --check
uv run python -B -m scripts.operations.runtime.config_preflight --help
uv run mypy src/app/settings
```

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[sections/](sections)**
  - [\_\_init\_\_.py](sections/__init__.py) — 组织 Settings 扁平字段的线性分域继承链；应用和部署工具只从 `app.settings.config` 导入公共 API。
  - [\_shared.py](sections/_shared.py) — 集中声明 Settings 分域复用的容量单位，以及身份引用、本地路径和实现选择字段的展示合同文本。
  - [audit.py](sections/audit.py) — 声明业务审计和受管制品的固定保留策略。
  - [conversation\_storage.py](sections/conversation_storage.py) — 声明各职责 PostgreSQL Secret、共同存储代次及会话、容量和灾备预算。
  - [model.py](sections/model.py) — 声明日常问答模型 provider 引用、私密凭证文件和实现专属目标，并登记到中立运行 DTO 的投影关系。
  - [runtime.py](sections/runtime.py) — 声明 Uvicorn 监听、发布身份、部署标签、日志级别和进程级资源预算等基础运行字段。
- [\_\_init\_\_.py](__init__.py) — 标识运行配置包；应用与部署工具通过 `app.settings.config` 访问 Schema、加载、投影和诊断接口。
- [config.py](config.py) — 集中重导出 Settings、唯一加载器、字段元数据、运行投影、诊断和部署派生 API，不实现第二条配置路径。
- [deployment.py](deployment.py) — 运行配置环境键、值来源和容器部署暴露合同的唯一派生边界。
- [diagnostics.py](diagnostics.py) — 从 Settings 字段元数据派生职责分组、本地路径、输入语义和合法值说明，不读取配置值。
- [field\_metadata.py](field_metadata.py) — Settings 字段 Schema 的路径、投影、激活、部署和值处理元数据合同。
- [formal\_environment.py](formal_environment.py) — 解析和渲染原生工作台交给 systemd 的环境文件，核对运行账户能读取的凭据引用。
- [invariant\_view.py](invariant_view.py) — 提供当前 Settings 的组合规则查询与实例校验。
- [invariants.py](invariants.py) — 根据调用方传入的 Pydantic 字段 Schema 构造并执行 Settings 无关的跨字段组合不变量。
- [loader.py](loader.py) — 按固定优先级读取环境和 Secret 文件，拒绝来源冲突与未知键，并返回冻结 Settings 及来源快照。
- [models.py](models.py) — 为工作台和后台任务构造一致的存储、任务与模型配置。
- [projection.py](projection.py) — Settings Schema 到外部运行 DTO 的语义投影视图。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
