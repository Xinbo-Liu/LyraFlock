"""登记部署命令、参数、帮助和处理器键，供文档、实例入口与解析器共用。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Final

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_DEFAULT_COMMAND_NAME,
    DEPLOYMENT_PROFILE_SCHEMA,
)
from agent_contracts.deployment.container import DEPLOYMENT_SERVICE_ROLES
from agent_contracts.deployment.instance_spec import (
    CONFIGURATION_SCHEMA,
    DEFAULT_SWITCH_WINDOW_SECONDS,
    MAX_SWITCH_WINDOW_SECONDS,
)
from agent_contracts.deployment.release import DEPLOYMENT_PLAN_MODES
from agent_contracts.deployment.storage.backup import (
    POSTGRES_BACKUP_PREVIEW_SCHEMA,
    POSTGRES_BACKUP_PRUNE_RESULT_SCHEMA,
    POSTGRES_BACKUP_VERIFICATION_SCHEMA,
)
from agent_contracts.plugins.management import PLUGIN_ACTIONS, PLUGIN_MANAGEMENT_SCHEMA, PLUGIN_TRANSITION_COMMANDS
from agent_contracts.runtime.model_configuration import MODEL_CONFIGURATION_ACTIONS, MODEL_CONFIGURATION_SCHEMA
from agent_contracts.runtime.network import NETWORK_SHOW_SCHEMA
from agent_contracts.runtime.tool_management import (
    TOOL_CATALOG_SCHEMA,
    TOOL_DESCRIPTION_SCHEMA,
    TOOL_DIFF_SCHEMA,
    TOOL_STATUS_SCHEMA,
    TOOL_VALIDATION_SCHEMA,
)
from deploy.cli_contract import (
    CLI_STREAM_COLOR_MODES,
    RELEASE_SUMMARY_SCHEMA,
    ArgumentProjection,
    CliArgumentSpec,
    CliExitPolicy,
    CliOutputKind,
    CliPrivilege,
    CliStreamColorMode,
    CliTimeoutClass,
    CommandDescription,
    DeploymentCommandEffect,
    ExecutionPolicy,
    HelpContract,
    HelpExample,
    HelpExampleKind,
    InteractionContract,
    OutputContract,
)
from deploy.control_plane.contracts import (
    CANDIDATE_ABORT_CONFIRMATION_PREFIX,
    CANDIDATE_CONFIRMATION_PREFIX,
    DEFAULT_HISTORY_LIMIT,
    DEFAULT_LOG_TAIL,
    DEPLOYMENT_EXPORT_RECEIPT_SCHEMA,
    DEPLOYMENT_EXPORT_SCHEMA,
    DOCTOR_SCHEMA,
    ENTRY_SCHEMA,
    HISTORY_SCHEMA,
    LOG_EVENT_SCHEMA,
    NODE_SERVICES_SCHEMA,
    PACKAGE_PLAN_SCHEMA,
    PLAN_SCHEMA,
    PREPARATION_SCHEMA,
    PROMOTION_CONFIRMATION_PREFIX,
    PROMOTION_READINESS_SCHEMA,
    QUICK_STATUS_SCHEMA,
    ROTATION_STATUS_SCHEMA,
    RUN_SCHEMA,
    STATUS_SCHEMA,
    STORAGE_SCHEMA_STATUS_SCHEMA,
    SUPPORT_BUNDLE_SCHEMA,
    WORKBENCH_LOG_EVENT_SCHEMA,
)
from deploy.evidence_contracts import (
    DEFAULT_EVIDENCE_LIMIT,
    DEFAULT_EVIDENCE_SINCE,
    EVIDENCE_OTLP_SCHEMA,
    EVIDENCE_QUERY_SCHEMA,
    EVIDENCE_SUMMARY_SCHEMA,
)


def _help(
    summary: str,
    description: str,
    category: str,
    *examples: HelpExample,
) -> HelpContract:
    """构造命令帮助、分类与调用示例。"""

    return HelpContract(summary, description, category, tuple(examples))


def _direct(*arguments: str, note: str | None = None) -> HelpExample:
    """登记无需替换现场值的调用示例。"""

    return HelpExample(HelpExampleKind.DIRECT, tuple(arguments), note)


def _template(*arguments: str, note: str) -> HelpExample:
    """登记带显式现场值来源说明的调用模板。"""

    return HelpExample(HelpExampleKind.TEMPLATE, tuple(arguments), note)


def _document_output(
    contract_id: str,
    *additional_contract_ids: str,
    exit_policy: CliExitPolicy = CliExitPolicy.SUCCESS,
) -> OutputContract:
    """构造单文档输出及其允许的 Schema 闭集。"""

    return OutputContract(CliOutputKind.DOCUMENT, (contract_id, *additional_contract_ids), exit_policy)


_QUERY_NONE: Final[ExecutionPolicy] = ExecutionPolicy(CliPrivilege.NONE, CliTimeoutClass.QUERY)
_QUERY_ROOT: Final[ExecutionPolicy] = ExecutionPolicy(CliPrivilege.LINUX_ROOT, CliTimeoutClass.QUERY)
_QUERY_DEPLOYED_ROOT: Final[ExecutionPolicy] = ExecutionPolicy(CliPrivilege.DEPLOYED_LINUX_ROOT, CliTimeoutClass.QUERY)
_EXTENDED_NONE: Final[ExecutionPolicy] = ExecutionPolicy(CliPrivilege.NONE, CliTimeoutClass.EXTENDED)
_EXTENDED_ROOT: Final[ExecutionPolicy] = ExecutionPolicy(CliPrivilege.LINUX_ROOT, CliTimeoutClass.EXTENDED)
_NO_INTERACTION: Final[InteractionContract] = InteractionContract()

_PROFILE = CliArgumentSpec(
    ("--profile",),
    "profile",
    Path,
    help="选择部署实例的 Profile；活动运维读取冻结配置，deploy 使用显式的待发布配置",
)
_DEPLOYMENT_ROOT = CliArgumentSpec(
    ("--deployment-root",), "deployment_root", Path, help="显式选择实例部署根；已安装入口固定绑定自身根"
)
_TARGET = (_PROFILE, _DEPLOYMENT_ROOT)
_PROFILE_ENV = CliArgumentSpec(("--env",), "env_file", Path, help="完整部署 env")
_PROFILE_PROTECTED_INSTANCES = CliArgumentSpec(
    ("--protected-instances-file",), "protected_instances_file", Path,
    help="显式登记其他受保护实例的只读清单绝对路径",
)
_PROFILE_KNOWLEDGE_INSTALLATION = CliArgumentSpec(
    ("--knowledge-installation",), "knowledge_installation", Path, help="知识库 root 安装记录的绝对路径",
)
_PROFILE_COMMAND_NAME = CliArgumentSpec(
    ("--command-name",), "command_name", help="实例的宿主命令名",
)
_PROFILE_NETWORK_CIDR = CliArgumentSpec(
    ("--network-cidr",), "network_cidr", help="正式实例私有 IPv4 /24 子网；省略时采用拓扑模板",
)
_SOURCE_ROOT = CliArgumentSpec(
    ("--source-root",), "source_root", Path, required=True, help="受管源码根；选择 --package 时为已解包标准包根"
)
_PACKAGE_INPUT = CliArgumentSpec(
    ("--package",), "package_input", action="store_true", help="以标准包描述和预制镜像为输入，不要求 Git 检出"
)
_PLAN_FILE = CliArgumentSpec(
    ("--plan",),
    "plan",
    Path,
    required=True,
    help="已登记 plan 文件；真实路径由 lyfk status 或 lyfk history 展示",
)
_EVIDENCE_SINCE = CliArgumentSpec(
    ("--since",),
    "since",
    default=DEFAULT_EVIDENCE_SINCE,
    help="查询起点：正整数 d/h/m/s 相对窗口或带时区 RFC3339",
)
_EVIDENCE_UNTIL = CliArgumentSpec(
    ("--until",),
    "until",
    help="查询终点：带时区 RFC3339；省略时以当前 UTC 为终点",
)


def _plugin_command_specs() -> tuple[CommandDescription, ...]:
    """从受限动作闭集登记管理命令，人工与机器入口保持同一参数和副作用合同。"""
    specifications = []
    labels = {"list": "列出实例插件", "status": "查看插件状态", "validate": "验证插件配置",
              "enable": "启用插件", "disable": "停用插件", "refresh": "刷新插件资源",
              "operation": "查询插件管理操作", "configuration": "读取插件实例配置", "configure": "保存插件实例配置",
              "validate-draft": "纯校验插件配置草稿", "probe": "探测 MCP 协议与目录元数据"}
    for action in PLUGIN_ACTIONS:
        mutation = action in {"enable", "disable", "refresh", "configure"}
        description = "通过已绑定实例的私有控制端点管理插件；操作回执可按原 ID 查询。"
        if action == "configure":
            description = ("按预期修订保存配置。结果未知时，先用机器命令 plugins-configuration "
                           "读取完整配置并核对当前修订，避免重复提交。")
        elif action == "configuration":
            description = "人工入口显示插件身份和配置修订；机器命令 plugins-configuration 返回完整非秘密策略 JSON。"
        elif action == "validate-draft":
            description = "按当前修订和部署准入校验草稿，返回摘要与时间，不保存配置、读取凭据或建立连接。"
        elif action == "probe":
            description = ("使用草稿连接上游，只读取协议和目录元数据并保存回执，可按原操作 ID 查询。"
                           "草稿和启用状态保持原样，全程不调用业务工具。")
        arguments = [*_TARGET, CliArgumentSpec(("--runtime-root",), "runtime_root", Path,
                                               help="明确选择本机应用运行根，与部署实例参数互斥")]
        if mutation or action in {"validate-draft", "probe"}:
            arguments.append(CliArgumentSpec(("plugin_id",), "plugin_id", help="plugins list 中的稳定插件身份"))
            if action != "validate-draft":
                operation_help = "重试沿用原操作 ID，关联同一次操作"
                if action == "configure":
                    operation_help = "关联可能发生的资源转换，不能复用已占用 ID；配置保存结果仍须核对当前修订"
                elif action == "probe":
                    operation_help = "结果未知时按原 ID 查询回执；再次探测使用新的 ID"
                arguments.append(CliArgumentSpec(("--operation-id",), "operation_id", help=operation_help))
            example = _template("<PLUGIN_ID>", note="使用本实例 plugins list 返回的稳定身份。")
            if action in {"configure", "validate-draft", "probe"}:
                arguments.append(CliArgumentSpec(("--configuration-file",), "configuration_file", Path, required=True,
                    help=("PluginProbeDraft JSON，configuration 只含 connection、protocol、limits，"
                          "外层含 expected_revision"
                          if action == "probe" else
                          "PluginConfigurationUpdate JSON，含 expected_revision 和 configuration。"
                          "OCR 配置按操作选择 ocr_activation 或 ocr_models")))
                note = "提供当前修订和连接草稿。" if action == "probe" else "提供当前修订及所选操作的配置字段。"
                if action == "configure":
                    note += "保存结果与资源生效分别核对。"
                elif action == "validate-draft":
                    note += "纯校验不保存草稿。"
                else:
                    note += "探测不保存或启用草稿。"
                example = _template("<PLUGIN_ID>", "--configuration-file", "<JSON_FILE>", note=note)
        elif action == "operation":
            arguments.append(CliArgumentSpec(("operation_id",), "operation_id", help="先前返回的管理操作 ID"))
            example = _template("<OPERATION_ID>", note="使用管理提交返回的原操作 ID 查询。")
        elif action in {"status", "configuration"}:
            arguments.append(CliArgumentSpec(("plugin_id",), "plugin_id", help="plugins list 中的稳定插件身份"))
            example = _template("<PLUGIN_ID>", note="使用本实例 plugins list 返回的稳定身份。")
        else:
            arguments.append(CliArgumentSpec(("--plugin",), "plugin_id",
                                             help="只查询指定插件，省略时查询本实例全部插件"))
            example = _direct()
        specifications.append(CommandDescription(
            "plugins-" + action,
            DeploymentCommandEffect.PRODUCTION if mutation or action == "probe" else DeploymentCommandEffect.READ_ONLY,
            tuple(arguments), "plugins", _QUERY_DEPLOYED_ROOT if mutation else _QUERY_NONE,
            _NO_INTERACTION, _document_output(PLUGIN_MANAGEMENT_SCHEMA, exit_policy=CliExitPolicy.DOCUMENT_EXIT_CODE),
            _help(labels[action], description, "常用", example),
            operator_path=("plugins", action),
        ))
    return tuple(specifications)


def _model_command_specs() -> tuple[CommandDescription, ...]:
    """登记模型配置管理的实例参数、帮助信息与输出合同。"""
    labels = {"list": "列出已登记模型", "prepare": "准备新登记模型", "activate": "切换新任务默认模型",
              "show": "查看实例模型配置", "update": "保存实例模型配置",
              "history": "读取模型配置历史", "restore": "恢复历史模型参数"}
    result = []
    for action in MODEL_CONFIGURATION_ACTIONS:
        arguments = [*_TARGET, CliArgumentSpec(("--runtime-root",), "runtime_root", Path,
                                               help="明确选择本机应用运行根，与部署实例参数互斥")]
        if action not in {"list", "prepare"}:
            arguments.append(
                CliArgumentSpec(("--model-ref",), "model_ref", required=True, help="model list 返回的模型引用")
            )
        if action == "activate":
            arguments.append(CliArgumentSpec(("--expected-model-ref",), "expected_model_ref", required=True,
                                             help="当前新任务默认模型引用"))
            example = _template(
                "--model-ref", "<MODEL>", "--expected-model-ref", "<CURRENT>", note="从 model list 取得当前选择。"
            )
        elif action == "update":
            arguments.append(CliArgumentSpec(("--file",), "file", Path, required=True,
                help="完整 ModelConfigurationUpdate JSON，含 configuration 和 expected_revision"))
            example = _template(
                "--model-ref",
                "<MODEL>",
                "--file",
                "<CONFIGURATION_JSON>",
                note="从 model show 的当前策略编辑，保留所见修订。",
            )
        elif action == "restore":
            arguments.extend((CliArgumentSpec(("--revision",), "revision", int, required=True, help="恢复目标修订"),
                CliArgumentSpec(("--expected-revision",), "expected_revision", int, required=True,
                                help="model show 返回的当前修订")))
            example = _template("--model-ref", "<MODEL>", "--revision", "<TARGET>", "--expected-revision", "<CURRENT>",
                                note="恢复会追加新修订，原任务不变。")
        elif action == "history":
            arguments.append(CliArgumentSpec(("--before",), "before", int, help="读取此修订之前的二十条记录"))
            example = _template("--model-ref", "<MODEL>", note="从 model list 取得模型引用。")
        else:
            example = (
                _template("--model-ref", "<MODEL>", note="从 model list 取得模型引用。")
                if action == "show"
                else _direct()
            )
        mutation = action in {"update", "restore", "activate", "prepare"}
        result.append(CommandDescription("model-" + action,
            DeploymentCommandEffect.PRODUCTION if mutation else DeploymentCommandEffect.READ_ONLY,
            tuple(arguments), "model_configuration",
            _QUERY_DEPLOYED_ROOT if mutation else _QUERY_NONE,
            _NO_INTERACTION,
            _document_output(MODEL_CONFIGURATION_SCHEMA, exit_policy=CliExitPolicy.DOCUMENT_EXIT_CODE),
            _help(labels[action], "实例生成策略与任务快照分开，保存后新任务生效。", "常用", example),
            operator_path=("model", action)))
    return tuple(result)


def _plugin_transition_specs() -> tuple[CommandDescription, ...]:
    """MCP 登记及中断恢复使用已绑定实例的维护入口。"""
    labels = {"register": "登记新的 MCP 实例", "resume": "显式恢复原插件登记操作"}
    result = []
    for action in PLUGIN_TRANSITION_COMMANDS:
        arguments = [*_TARGET,
            CliArgumentSpec(("--preview",), "preview", action="store_true", help="只读预览，不暂存、不追加修订")]
        if action == "resume":
            arguments.append(CliArgumentSpec(("operation_id",), "operation_id", help="原登记操作 ID"))
            example = _template("<OPERATION_ID>", note="只恢复原回执记录的声明和策略，继续核对全部摘要。")
        else:
            arguments.extend((
                CliArgumentSpec(("plugin_id",), "plugin_id", help="稳定 MCP 插件身份"),
                CliArgumentSpec(("--operation-id",), "operation_id", required=True, help="本次登记的唯一操作 ID"),
                CliArgumentSpec(("--expected-revision",), "expected_revision", int, required=True,
                                help="新增登记固定为 0，已有身份不能重复登记"),
                CliArgumentSpec(("--expected-deployment-sha256",), "expected_deployment_sha256",
                                help="预览返回的完整规范部署摘要；执行时必填"),
            ))
            arguments.append(CliArgumentSpec(("--deployment-file",), "target_deployment_file", Path, required=True,
                help="完整目标 schema 2 声明；其他插件的配置必须不变"))
            example = _template("<PLUGIN_ID>", "--operation-id", "<NEW_ID>", "--expected-revision", "<REVISION>",
                "--deployment-file", "<JSON_FILE>", "--preview",
                note="新增登记的 REVISION 为 0；预览无写入，执行要求停服和部署摘要匹配。")
        result.append(CommandDescription("plugins-" + action, DeploymentCommandEffect.PRODUCTION,
            tuple(arguments), "plugin_transition", _EXTENDED_ROOT, _NO_INTERACTION,
            _document_output(PLUGIN_MANAGEMENT_SCHEMA, exit_policy=CliExitPolicy.DOCUMENT_EXIT_CODE),
            _help(labels[action], "实际变更须取得实例维护排他锁。中断后按原操作显式恢复，启动过程不会自动重放。",
                  "部署与恢复", example),
            operator_path=("plugins", action)))
    return tuple(result)


def _configuration_specs() -> tuple[CommandDescription, ...]:
    desired = CliArgumentSpec(("--desired",), "desired", Path, required=True, help="实例的三份期望配置所在目录")
    output = CliArgumentSpec(("--output",), "output", Path, required=True, help="存放生成物的新目录")
    result = [CommandDescription("config-status", DeploymentCommandEffect.READ_ONLY, (
        CliArgumentSpec(("--instance-root",), "instance_root", Path, required=True, help="实例活动配置根"),),
        "configuration", _QUERY_ROOT, _NO_INTERACTION,
        _document_output(CONFIGURATION_SCHEMA, exit_policy=CliExitPolicy.DOCUMENT_EXIT_CODE),
        _help("查询活动配置和模型目录", "按服务列出各用途、容量与归属，并核对期望源及冻结运行投影。", "部署与恢复",
              _template("--instance-root", "<INSTANCE>", note="选择业务节点上的实例配置根。")),
        operator_path=("config", "status"), instance_argument="--instance-root")]
    result.append(CommandDescription(
        "config-compile", DeploymentCommandEffect.PREPARATION, (desired, output),
        "configuration", _EXTENDED_NONE, _NO_INTERACTION,
        _document_output(CONFIGURATION_SCHEMA, exit_policy=CliExitPolicy.DOCUMENT_EXIT_CODE),
        _help("编译实例和各节点配置", "使用实例身份、模型服务目录和插件声明生成本次配置。", "部署与恢复",
              _template("--desired", "<DESIRED>", "--output", "<GENERATION>", note="输出到独立目录。")),
        operator_path=("config", "compile"), instance_argument="--desired",
    ))
    result.append(CommandDescription(
        "config-init", DeploymentCommandEffect.PRODUCTION, (
            desired,
            CliArgumentSpec(("--instance-root",), "instance_root", Path, required=True, help="尚未创建的实例管理目录"),
            CliArgumentSpec(("--expected",), "expected", required=True, help="编译得到的完整配置摘要"),
            CliArgumentSpec(("--deployment-lock",), "deployment_lock", Path, required=True, help="本实例的部署锁文件"),
        ),
        "configuration", _EXTENDED_ROOT, _NO_INTERACTION,
        _document_output(CONFIGURATION_SCHEMA, exit_policy=CliExitPolicy.DOCUMENT_EXIT_CODE),
        _help("初始化 OCI 实例配置", "从本机声明生成独立管理入口，不启动容器或模型。", "部署与恢复",
              _template("--desired", "<DESIRED>", "--instance-root", "<INSTANCE>", "--expected", "<EXPECTED>",
                        "--deployment-lock", "<LOCK>", note="在新实例上执行一次，服务启动后再核验模型。")),
        operator_path=("config", "init"),
    ))
    instance_root = CliArgumentSpec(("--instance-root",), "instance_root", Path, required=True, help="实例配置根")
    result.append(CommandDescription("config-restore-projections", DeploymentCommandEffect.PRODUCTION, (
        instance_root, CliArgumentSpec(("--expected",), "expected", required=True, help="当前活动配置的完整摘要")),
        "configuration", _EXTENDED_ROOT, _NO_INTERACTION,
        _document_output(CONFIGURATION_SCHEMA, exit_policy=CliExitPolicy.DOCUMENT_EXIT_CODE),
        _help("恢复当前代模型投影", "核对冻结源和在用消费者，恢复模型目录、协议回执与发布证明。", "部署与恢复",
              _template("--instance-root", "<INSTANCE>", "--expected", "<EXPECTED>",
                        note="仅恢复只读展示文件；其他部署漂移必须先按原发布操作处理。")),
        operator_path=("config", "restore-projections"), instance_argument="--instance-root"))
    receipts = CliArgumentSpec(("--receipts",), "receipts", Path, required=True, help="候选代的推理节点回执目录")
    operation = (CliArgumentSpec(("--expected",), "expected", required=True, help="当前活动配置的完整摘要"),
              CliArgumentSpec(("--operation",), "operation", required=True, help="本次发布的唯一操作号"))
    window = CliArgumentSpec(("--window",), "window", int, default=DEFAULT_SWITCH_WINDOW_SECONDS,
                             help=f"排空、切换与验证窗口秒数，范围为 1 到 {MAX_SWITCH_WINDOW_SECONDS}")
    for action, title in (
        ("publish", "按用途发布模型端点与容量"),
        ("add-models", "在当前工作台追加模型服务与用途绑定"),
    ):
        arguments = (instance_root, receipts, *operation, window)
        result.append(CommandDescription("config-" + action, DeploymentCommandEffect.PRODUCTION, arguments,
            "configuration", _EXTENDED_ROOT, _NO_INTERACTION,
            _document_output(CONFIGURATION_SCHEMA, exit_policy=CliExitPolicy.DOCUMENT_EXIT_CODE),
            _help(title, "核对本机、共享节点和活动摘要，保留在途任务并验证发布结果。", "部署与恢复",
                  _template("--instance-root", "<INSTANCE>", "--receipts", "<RECEIPTS>", "--expected", "<EXPECTED>",
                            "--operation", "<OPERATION>", note="操作号复用于本次中断重试。")),
            operator_path=("config", action), instance_argument="--instance-root"))
    return tuple(result)


COMMAND_DESCRIPTIONS: Final[tuple[CommandDescription, ...]] = (
    *_configuration_specs(),
    *(
        CommandDescription(
            "node-" + action,
            effect,
            (
                CliArgumentSpec(
                    ("--instance-root",), "instance_root", Path, required=action != "status", help="实例配置根"
                ),
                *(
                    (CliArgumentSpec(("--plan",), "node_plan", Path, help="只读核对一个冻结节点分片"),)
                    if action == "status"
                    else ()
                ),
            ),
            "node_services",
            _EXTENDED_ROOT,
            _NO_INTERACTION,
            _document_output(NODE_SERVICES_SCHEMA, exit_policy=CliExitPolicy.DOCUMENT_EXIT_CODE),
            _help(
                title,
                "按本机身份选择实例角色，核对共享服务与本实例容器的实际镜像和状态。",
                "部署与恢复",
                _template("--instance-root", "<INSTANCE>", note="按机器身份选择活动节点分片。"),
            ),
            operator_path=("node", action),
            instance_argument="--instance-root",
        )
        for action, effect, title in (
            ("status", DeploymentCommandEffect.READ_ONLY, "核对本机角色"),
            ("apply", DeploymentCommandEffect.PRODUCTION, "安装或更新本机角色"),
            ("remove", DeploymentCommandEffect.PRODUCTION, "卸载本机角色"),
        )
    ),
    *_model_command_specs(),
    *_plugin_command_specs(),
    *_plugin_transition_specs(),
    CommandDescription(
        "tools-list",
        DeploymentCommandEffect.READ_ONLY,
        (),
        "tools_list",
        _QUERY_NONE,
        _NO_INTERACTION,
        _document_output(TOOL_CATALOG_SCHEMA),
        _help("列出工具", "列出当前软件支持的模型工具；机器输出可作为 diff 输入。", "常用", _direct()),
        operator_path=("tools", "list"),
    ),
    CommandDescription(
        "tools-describe",
        DeploymentCommandEffect.READ_ONLY,
        (CliArgumentSpec(("tool_ref",), "tool_ref", help="稳定模型工具引用"),),
        "tools_describe",
        _QUERY_NONE,
        _NO_INTERACTION,
        _document_output(TOOL_DESCRIPTION_SCHEMA),
        _help(
            "描述工具",
            "查看工具输入、结果及操作策略。",
            "常用",
            _template("<TOOL_REF>", note="使用 tools list 返回的稳定引用，例如 calendar.query。"),
        ),
        operator_path=("tools", "describe"),
    ),
    CommandDescription(
        "tools-validate",
        DeploymentCommandEffect.READ_ONLY,
        (
            *_TARGET,
            CliArgumentSpec(("--runtime-root",), "runtime_root", Path, help="本地应用运行根；选择后同时核验实际绑定"),
        ),
        "tools_query",
        _QUERY_NONE,
        _NO_INTERACTION,
        _document_output(TOOL_VALIDATION_SCHEMA, exit_policy=CliExitPolicy.DOCUMENT_EXIT_CODE),
        _help("验证工具目录", "复用生产编译和绑定检查，不启动业务资源；未选实例时只验证软件定义。", "常用", _direct()),
        operator_path=("tools", "validate"),
    ),
    CommandDescription(
        "tools-status",
        DeploymentCommandEffect.READ_ONLY,
        (*_TARGET, CliArgumentSpec(("--runtime-root",), "runtime_root", Path, help="本地应用运行根")),
        "tools_query",
        _QUERY_NONE,
        _NO_INTERACTION,
        _document_output(TOOL_STATUS_SCHEMA, exit_policy=CliExitPolicy.DOCUMENT_EXIT_CODE),
        _help(
            "查看实例工具状态",
            "核验实际进程的装配样本并显示快照更新时间；不探测资源健康，也不评估成员权限。",
            "常用",
            _direct(),
        ),
        operator_path=("tools", "status"),
    ),
    CommandDescription(
        "tools-diff",
        DeploymentCommandEffect.READ_ONLY,
        (
            CliArgumentSpec(("--from",), "from_file", Path, required=True, help="原目录 JSON 文件"),
            CliArgumentSpec(("--to",), "to_file", Path, required=True, help="目标目录 JSON 文件"),
        ),
        "tools_diff",
        _QUERY_NONE,
        _NO_INTERACTION,
        _document_output(TOOL_DIFF_SCHEMA),
        _help(
            "比较工具目录",
            "区分工具增删、契约、权限、策略和说明变化。",
            "常用",
            _template(
                "--from",
                "<OLD_CATALOG>",
                "--to",
                "<NEW_CATALOG>",
                note="使用源码机器命令 tools-list 输出的完整 JSON 文件；人工展示文本不能作为输入。",
            ),
        ),
        operator_path=("tools", "diff"),
    ),
    CommandDescription(
        "network-show",
        DeploymentCommandEffect.READ_ONLY,
        (
            *_TARGET,
            CliArgumentSpec(("--runtime-root",), "runtime_root", Path, help="本机应用运行根；与部署实例选择互斥"),
        ),
        "network_show",
        _QUERY_NONE,
        _NO_INTERACTION,
        _document_output(NETWORK_SHOW_SCHEMA),
        _help("查看网络配置", "展示配置来源及轻量运行证据，不探测外部网络。", "常用", _direct()),
        operator_path=("network", "show"),
    ),
    CommandDescription(
        "entry-show",
        DeploymentCommandEffect.READ_ONLY,
        (*_TARGET, CliArgumentSpec(("--name",), "name", help="查询指定命令名的占用情况")),
        "entry_show",
        _QUERY_NONE,
        _NO_INTERACTION,
        _document_output(ENTRY_SCHEMA),
        _help("查看命令入口", "核验命令名称及所属实例，不执行入口文件。", "常用", _direct()),
        operator_path=("entry", "show"),
    ),
    CommandDescription(
        "profile-import",
        DeploymentCommandEffect.PROFILE_WRITE,
        (
            replace(_PROFILE_ENV, required=True),
            CliArgumentSpec(("--output",), "output", Path, required=True, help="稀疏 Profile 输出"),
            replace(_PROFILE_PROTECTED_INSTANCES, required=True),
            replace(_PROFILE_KNOWLEDGE_INSTALLATION, required=True),
            replace(_PROFILE_COMMAND_NAME, default=DEPLOYMENT_DEFAULT_COMMAND_NAME),
            _PROFILE_NETWORK_CIDR,
        ),
        "profile_import",
        _QUERY_ROOT,
        _NO_INTERACTION,
        _document_output(DEPLOYMENT_PROFILE_SCHEMA),
        _help(
            "导入 Profile",
            "把完整部署 env 安全折叠为稀疏 Profile。",
            "机器接口",
            _template(
                "--env",
                "<COMPLETE_ENV_FILE>",
                "--knowledge-installation",
                "<KNOWLEDGE_INSTALLATION>",
                "--output",
                "<PROFILE_OUTPUT>",
                "--protected-instances-file",
                "<PROTECTED_INSTANCES_FILE>",
                note="使用 root-only 绝对路径；输出父目录须已存在且目标文件不得已存在。",
            ),
        ),
    ),
    CommandDescription(
        "plan",
        DeploymentCommandEffect.READ_ONLY,
        (
            CliArgumentSpec(("--profile",), "profile", Path, required=True, help="部署 Profile 路径"),
            _SOURCE_ROOT,
            _PACKAGE_INPUT,
            CliArgumentSpec(
                ("--mode",),
                "mode",
                choices=DEPLOYMENT_PLAN_MODES,
                required=True,
                help="计划模式",
                operator_projection=ArgumentProjection.FIXED,
                operator_fixed_value="candidate",
            ),
        ),
        "plan",
        _QUERY_NONE,
        _NO_INTERACTION,
        _document_output(PLAN_SCHEMA, PACKAGE_PLAN_SCHEMA),
        _help(
            "生成发布计划",
            "只读计算当前候选发布计划，不授予部署权限。",
            "部署与恢复",
            _template(
                "--profile",
                "<PROFILE_FILE>",
                "--source-root",
                "<STAGED_SOURCE_ROOT>",
                note="Profile 来自 profile-import；源码根是本次待验收的完整 release 快照。",
            ),
        ),
        operator_path=("release", "plan"),
    ),
    CommandDescription(
        "candidate",
        DeploymentCommandEffect.CANDIDATE,
        (
            CliArgumentSpec(("--profile",), "profile", Path, required=True, help="部署 Profile 路径"),
            _SOURCE_ROOT,
            _PACKAGE_INPUT,
        ),
        "candidate",
        _EXTENDED_ROOT,
        InteractionContract(may_prompt=True, preview_contract_ids=(PLAN_SCHEMA, PACKAGE_PLAN_SCHEMA)),
        _document_output(RUN_SCHEMA),
        _help(
            "执行候选",
            "执行隔离候选、自检和受管清理。",
            "机器接口",
            _template(
                "--profile",
                "<PROFILE_FILE>",
                "--source-root",
                "<STAGED_SOURCE_ROOT>",
                note="仅供机器接口流程；现场路径与同批发布计划保持一致。",
            ),
        ),
        confirmation_prefix=CANDIDATE_CONFIRMATION_PREFIX,
    ),
    CommandDescription(
        "candidate-abort",
        DeploymentCommandEffect.CANDIDATE,
        (_PLAN_FILE,),
        "candidate_abort",
        _EXTENDED_ROOT,
        InteractionContract(may_prompt=True),
        _document_output(RUN_SCHEMA),
        _help(
            "清理候选",
            "按登记 journal 清理尚未进入正式发布的候选。",
            "部署与恢复",
            _template(
                "--plan",
                "<PLAN_FILE>",
                note="status 和 history 会显示真实计划路径；只使用对应候选的登记文件。",
            ),
        ),
        confirmation_prefix=CANDIDATE_ABORT_CONFIRMATION_PREFIX,
        operator_path=("candidate-abort",),
    ),
    CommandDescription(
        "promote",
        DeploymentCommandEffect.PRODUCTION,
        (_PLAN_FILE,),
        "promote",
        _EXTENDED_ROOT,
        InteractionContract(may_prompt=True, preview_contract_ids=(PROMOTION_READINESS_SCHEMA,)),
        _document_output(RUN_SCHEMA),
        _help(
            "正式发布",
            "按已验收 plan 执行正式发布。",
            "机器接口",
            _template(
                "--plan",
                "<PLAN_FILE>",
                note="仅供机器接口流程；使用候选验收产生的登记 plan 文件。",
            ),
        ),
        confirmation_prefix=PROMOTION_CONFIRMATION_PREFIX,
    ),
    CommandDescription(
        "package-prepare",
        DeploymentCommandEffect.PREPARATION,
        (
            CliArgumentSpec(
                ("--package-root",), "package_root", Path, required=True, help="已解包且保持原描述与成员身份的标准包根"
            ),
            *_TARGET,
            replace(_PROFILE_ENV, help="新安装的完整部署 env；与 --profile 互斥"),
            _PROFILE_PROTECTED_INSTANCES,
            replace(_PROFILE_KNOWLEDGE_INSTALLATION, help="完整 env 导入必需的知识库 root 安装记录绝对路径"),
            replace(
                _PROFILE_COMMAND_NAME, help=f"完整 env 导入的宿主命令名；省略时采用 {DEPLOYMENT_DEFAULT_COMMAND_NAME}"
            ),
            _PROFILE_NETWORK_CIDR,
            CliArgumentSpec(("--root",), "installation_root", Path, help="新安装的绝对根目录"),
            CliArgumentSpec(("--directory-name",), "directory_name", help="新安装的稳定实例目录名"),
        ),
        "package_prepare",
        _EXTENDED_ROOT,
        _NO_INTERACTION,
        _document_output(PREPARATION_SCHEMA),
        _help(
            "准备标准包",
            "在稳定位置保存管理材料与固定选择，返回可查询和续作的准备记录。"
            "新安装使用受信源码 lyfk 或已核验标准包 lyfk 的未绑定入口；"
            "完整布局及 env/Profile 示例见 deploy/OPERATIONS.md 的人工部署说明。",
            "部署与恢复",
            _template(
                "--package-root",
                "<PACKAGE_ROOT>",
                note="已安装入口沿用自身活动 Profile；更改配置时显式提供 --profile。"
                "未绑定源码或包入口另加 --deployment-root。",
            ),
        ),
        operator_path=("package", "prepare"),
    ),
    CommandDescription(
        "deploy",
        DeploymentCommandEffect.PRODUCTION,
        (
            *_TARGET,
            CliArgumentSpec(
                ("--source-root",),
                "source_root",
                Path,
                help="受管源码根；选择 --package 时为已解包标准包根",
            ),
            _PACKAGE_INPUT,
            CliArgumentSpec(
                ("--preparation",),
                "preparation_id",
                help="该实例已保存的容器包准备 ID；使用其固定包与 Profile",
            ),
        ),
        "deploy",
        _EXTENDED_ROOT,
        InteractionContract(tty_required=True, may_prompt=True, preview_contract_ids=(RELEASE_SUMMARY_SCHEMA,)),
        _document_output(RUN_SCHEMA),
        _help(
            "部署",
            "完成候选、自检、发布资格与一次确认切换。",
            "常用",
            _template(
                "--source-root",
                "<STAGED_SOURCE_ROOT>",
                note="使用已安装实例入口并沿用活动 release 的冻结 Profile；源码入口还须显式选择部署根。",
            ),
            _template(
                "--profile",
                "<PROFILE_FILE>",
                "--source-root",
                "<STAGED_SOURCE_ROOT>",
                note="变更本实例配置时提供待发布 Profile；已安装入口只接受自身部署根。"
                "首次安装使用未绑定源码或包入口，具体命令见 deploy/OPERATIONS.md 的人工部署说明。",
            ),
            _template(
                "--preparation",
                "<PREPARATION_ID>",
                note="已安装入口续作自身实例的准备记录；未绑定源码或包入口须同时提供 --deployment-root，"
                "或直接使用 package prepare 回执的完整命令。不能混用另一组源码或配置。",
            ),
        ),
        confirmation_prefix=PROMOTION_CONFIRMATION_PREFIX,
        operator_path=("deploy",),
    ),
    CommandDescription(
        "status",
        DeploymentCommandEffect.READ_ONLY,
        (
            *_TARGET,
            CliArgumentSpec(
                ("--quick",), "quick", action="store_true", help="仅快速检查活动登记、容器、systemd 与存储绑定"
            ),
        ),
        "status",
        _QUERY_NONE,
        _NO_INTERACTION,
        _document_output(STATUS_SCHEMA, QUICK_STATUS_SCHEMA),
        _help(
            "查看状态",
            "默认查询完整运行态；--quick 仅检查活动登记、容器、systemd 与存储绑定，并列出未采集范围。",
            "常用",
            _direct(),
            _direct("--quick"),
        ),
        operator_path=("status",),
    ),
    CommandDescription(
        "history",
        DeploymentCommandEffect.READ_ONLY,
        (
            *_TARGET,
            CliArgumentSpec(
                ("--limit",),
                "limit",
                int,
                default=DEFAULT_HISTORY_LIMIT,
                help="最多返回条数",
            ),
        ),
        "history",
        _QUERY_NONE,
        _NO_INTERACTION,
        _document_output(HISTORY_SCHEMA),
        _help("查看历史", "按更新时间查看当前登记发布历史。", "部署与恢复", _direct()),
        operator_path=("history",),
    ),
    CommandDescription(
        "doctor",
        DeploymentCommandEffect.READ_ONLY,
        _TARGET,
        "doctor",
        _QUERY_NONE,
        _NO_INTERACTION,
        _document_output(DOCTOR_SCHEMA, exit_policy=CliExitPolicy.DOCUMENT_EXIT_CODE),
        _help("运行诊断", "检查当前部署基础设施并返回稳定分级。", "常用", _direct()),
        operator_path=("doctor",),
    ),
    CommandDescription(
        "logs",
        DeploymentCommandEffect.READ_ONLY,
        (
            CliArgumentSpec(
                ("service",),
                "service",
                choices=(*DEPLOYMENT_SERVICE_ROLES, "all", "workbench"),
                help="部署容器、全部部署容器（all）或宿主工作台后端（workbench）",
            ),
            *_TARGET,
            CliArgumentSpec(
                ("--tail",),
                "tail",
                int,
                help=f"每个来源筛选前的最近行数；普通查看默认 {DEFAULT_LOG_TAIL}，按 Trace 查历史默认搜索时间窗",
            ),
            CliArgumentSpec(("--since",), "since", help="非零 h/m/s 降序整数组合（如 1h30m）或带时区 RFC3339 起点"),
            CliArgumentSpec(("--until",), "until", help="有限历史查询的带时区 RFC3339 终点"),
            CliArgumentSpec(("--follow",), "follow", action="store_true", help="持续跟随"),
            CliArgumentSpec(
                ("--expand-success",), "expand_success", action="store_true", help="人工有限查询逐条展示成功核权"
            ),
            CliArgumentSpec(("--trace-id",), "trace_id", help="Trace 过滤"),
            CliArgumentSpec(("--after-cursor",), "after_cursor", help="工作台按号历史查询的续查游标"),
            CliArgumentSpec(
                ("--color",),
                "color",
                choices=CLI_STREAM_COLOR_MODES,
                default=CliStreamColorMode.AUTO.value,
                help="人工颜色策略",
            ),
        ),
        "logs",
        _QUERY_NONE,
        _NO_INTERACTION,
        OutputContract(CliOutputKind.STREAM, (LOG_EVENT_SCHEMA, WORKBENCH_LOG_EVENT_SCHEMA)),
        _help(
            "查看日志",
            "读取或跟随部署容器、宿主工作台后端的日志。部署实例参数仅适用于容器。",
            "常用",
            _direct("all"),
            _direct("workbench", "--follow"),
        ),
        operator_path=("logs",),
    ),
    CommandDescription(
        "evidence-query",
        DeploymentCommandEffect.READ_ONLY,
        (
            *_TARGET,
            CliArgumentSpec(("--otlp",), "otlp", action="store_true", help="输出同次查询的 OTLP/HTTP JSON 日志与 Span"),
            CliArgumentSpec(("--trace-id",), "trace_id", required=True, help="Trace ID"),
            _EVIDENCE_SINCE,
            _EVIDENCE_UNTIL,
            CliArgumentSpec(
                ("--limit",),
                "limit",
                int,
                default=DEFAULT_EVIDENCE_LIMIT,
                help="最多返回事件数（1–1000）",
            ),
        ),
        "evidence_query",
        _QUERY_NONE,
        _NO_INTERACTION,
        _document_output(EVIDENCE_QUERY_SCHEMA, EVIDENCE_OTLP_SCHEMA, exit_policy=CliExitPolicy.PARTIAL_COLLECTION),
        _help(
            "查询证据",
            "按 Trace 查询有界统一证据。",
            "证据与支持",
            _template(
                "--trace-id",
                "<TRACE_ID>",
                note="从 API 的 X-Trace-Id 响应头或 lyfk logs 输出中的“链路”字段复制真实值。",
            ),
        ),
        operator_path=("evidence", "query"),
    ),
    CommandDescription(
        "evidence-summary",
        DeploymentCommandEffect.READ_ONLY,
        (
            *_TARGET,
            _EVIDENCE_SINCE,
            _EVIDENCE_UNTIL,
        ),
        "evidence_summary",
        _QUERY_NONE,
        _NO_INTERACTION,
        _document_output(EVIDENCE_SUMMARY_SCHEMA, exit_policy=CliExitPolicy.PARTIAL_COLLECTION),
        _help(
            "汇总证据",
            "汇总有界时间窗的统一证据来源。",
            "证据与支持",
            _direct(),
        ),
        operator_path=("evidence", "summary"),
    ),
    CommandDescription(
        "deployment-export",
        DeploymentCommandEffect.SUPPORT_WRITE,
        (
            *_TARGET,
            CliArgumentSpec(
                ("--preparation",), "preparation_id", help="只导出该实例的明确准备记录；无活动版本时可选唯一记录"
            ),
            CliArgumentSpec(("--output",), "output", Path, help="受控目录中的新绝对文件路径；省略时使用实例导出目录"),
            CliArgumentSpec(
                ("--stdout",), "stdout", action="store_true", help="将完整现场清单以 JSON 输出到标准输出，不保存文件"
            ),
            CliArgumentSpec(
                ("--observe",), "observe", action="store_true", help="附加一次有界快速观察；默认只读静态材料"
            ),
        ),
        "deployment_export",
        _QUERY_NONE,
        _NO_INTERACTION,
        _document_output(
            DEPLOYMENT_EXPORT_RECEIPT_SCHEMA, DEPLOYMENT_EXPORT_SCHEMA, exit_policy=CliExitPolicy.PARTIAL_COLLECTION
        ),
        _help(
            "导出部署清单",
            "读取当前实例的静态材料，受控保存现场清单；保存成功与部署健康分别表达。",
            "证据与支持",
            _direct(note="已安装入口导出自身实例；未绑定源码或包入口须显式提供 --profile 或 --deployment-root。"),
        ),
        operator_path=("deployment-export",),
    ),
    CommandDescription(
        "support-bundle",
        DeploymentCommandEffect.SUPPORT_WRITE,
        (
            *_TARGET,
            CliArgumentSpec(("--output",), "output", Path, required=True, help="不允许覆盖的输出文件"),
            CliArgumentSpec(("--trace-id",), "trace_id", help="可选 Trace ID"),
            _EVIDENCE_SINCE,
            _EVIDENCE_UNTIL,
        ),
        "support_bundle",
        _QUERY_ROOT,
        _NO_INTERACTION,
        _document_output(SUPPORT_BUNDLE_SCHEMA, exit_policy=CliExitPolicy.PARTIAL_COLLECTION),
        _help(
            "生成支持包",
            "生成容量有界、凭据脱敏且不覆盖现有文件的支持包。",
            "证据与支持",
            _template(
                "--output",
                "<NEW_BUNDLE_FILE>",
                note="使用 root-only 目录中的新绝对路径；目标文件必须尚不存在。",
            ),
        ),
        operator_path=("support-bundle",),
    ),
    CommandDescription(
        "storage-schema-status",
        DeploymentCommandEffect.READ_ONLY,
        _TARGET,
        "storage_schema_status",
        _QUERY_NONE,
        _NO_INTERACTION,
        _document_output(STORAGE_SCHEMA_STATUS_SCHEMA),
        _help(
            "查看存储结构状态",
            "展示全部登记域的版本、结构摘要与发布声明版本；此查询不复核现场目录或授予发布资格。",
            "存储",
            _direct(),
        ),
        operator_path=("storage", "schema-status"),
    ),
    CommandDescription(
        "rotation-status",
        DeploymentCommandEffect.READ_ONLY,
        _TARGET,
        "rotation_status",
        _QUERY_NONE,
        _NO_INTERACTION,
        _document_output(ROTATION_STATUS_SCHEMA),
        _help(
            "查看轮换状态",
            "查询证书与凭据材料的安全元数据状态。",
            "安全材料",
            _direct(),
        ),
        operator_path=("rotation", "status"),
    ),
    CommandDescription(
        "backup-list",
        DeploymentCommandEffect.READ_ONLY,
        _TARGET,
        "backup_list",
        _QUERY_ROOT,
        _NO_INTERACTION,
        _document_output(POSTGRES_BACKUP_PREVIEW_SCHEMA),
        _help("列出备份", "列出备份 catalog 和默认保留预览。", "存储", _direct()),
        operator_path=("backup", "list"),
    ),
    CommandDescription(
        "backup-verify",
        DeploymentCommandEffect.READ_ONLY,
        (*_TARGET, CliArgumentSpec(("--backup-set-ref",), "backup_set_ref", required=True, help="备份组安全引用")),
        "backup_verify",
        _EXTENDED_ROOT,
        _NO_INTERACTION,
        _document_output(POSTGRES_BACKUP_VERIFICATION_SCHEMA),
        _help(
            "验证备份",
            "真实解密验证指定备份组。",
            "存储",
            _template(
                "--backup-set-ref",
                "<BACKUP_SET_REF>",
                note="先运行 lyfk backup list，再从“保留”项复制真实备份引用。",
            ),
        ),
        operator_path=("backup", "verify"),
    ),
    CommandDescription(
        "backup-prune-preview",
        DeploymentCommandEffect.READ_ONLY,
        _TARGET,
        "backup_prune_preview",
        _QUERY_ROOT,
        _NO_INTERACTION,
        _document_output(POSTGRES_BACKUP_PREVIEW_SCHEMA),
        _help(
            "预览备份清理",
            "生成备份保留与删除预览。",
            "机器接口",
            _template(
                "--deployment-root",
                "<DEPLOYMENT_ROOT>",
                note="从目标实例 lyfk entry show 的“部署根”字段复制绝对路径。",
            ),
        ),
    ),
    CommandDescription(
        "backup-prune",
        DeploymentCommandEffect.PRODUCTION,
        _TARGET,
        "backup_prune",
        _EXTENDED_ROOT,
        InteractionContract(may_prompt=True, preview_contract_ids=(POSTGRES_BACKUP_PREVIEW_SCHEMA,)),
        _document_output(POSTGRES_BACKUP_PRUNE_RESULT_SCHEMA),
        _help(
            "清理旧备份",
            "验证最新保留制品并按 catalog 摘要清理旧备份。",
            "存储",
            _direct(note="先预览并确认目录摘要；仅有保留组时仍在锁内核验，成功后返回零删除回执。"),
        ),
        confirmation_prefix="PRUNE_BACKUPS_",
        operator_path=("backup", "prune"),
    ),
)
