"""把 kbctl 固定逐字段参数解析并委托给类型化应用端口。

解析器不接受通用 payload、请求文件、客户端路径、Shell 文本或容器启动参数。
Linux 调用者与容器直启边界由 root 所有启动器及其宿主绑定验证，不能由可伪造
的 argv 或环境变量代替。
"""

from __future__ import annotations

import argparse
import hmac
import json
import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Final, NoReturn

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.domain.execution.execution_output import AccessPublicationHintV1, KbctlExecutionEnvelopeV1
from knowledge_base.domain.execution.local_launcher import LAUNCHER_REQUEST_TARGET_V1
from knowledge_base.domain.foundation.version import require_release_selected_knowledge_contract_baseline_v1
from knowledge_base.domain.governance.binding_identity import KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_BINDING_ID_V1
from knowledge_base.domain.governance.control import (
    ACTIVE_ADMINISTRATIVE_COMMANDS_V1,
    SESSION_BOUND_ADMINISTRATIVE_COMMANDS_V1,
    AdministrativeCommandInvocationV1,
    AdministrativeCommandPayloadV1,
    AdministrativeCommandRequestV1,
    AdministrativeCommandTypeV1,
    BuildAttemptCancelPayloadV1,
    DatabaseMigrationInvocationV1,
    DatabaseMigrationResultV1,
    ImportPackageAcceptPayloadV1,
    ImportPackageProcessingInvocationV1,
    ImportPackageProcessingRequestV1,
    InternalControlCommandV1,
    InternalControlTaskResultV1,
    InternalDueTaskSetV1,
    InternalScheduledInvocationV1,
    KbctlInvocationV1,
    KnowledgeAudienceKindV1,
    KnowledgeVersionActivatePayloadV1,
    KnowledgeVersionBuildPayloadV1,
    KnowledgeVersionBuildProcessingInvocationV1,
    KnowledgeVersionBuildProcessingRequestV1,
    KnowledgeVersionDeactivatePayloadV1,
    KnowledgeVersionDeletePayloadV1,
    LauncherInvocationV1,
    MaterialAccessAssignPayloadV1,
    OperationStatusInvocationV1,
    OperationStatusV1,
    SourceGovernanceReviewItemV1,
    SourceReferencePayloadV1,
    SpaceClosePayloadV1,
    SpaceRegisterPayloadV1,
    require_caller_uid_v1,
)
from knowledge_base.domain.governance.management import ManagementQueryV1, ManagementViewV1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1

if TYPE_CHECKING:
    from knowledge_base.ports.control import (
        KbctlApplicationFactoryPort,
        KnowledgeControlApplicationPort,
        LauncherRuntimeProvider,
    )

_MAX_UINT64: Final[int] = (1 << 64) - 1
_POSITIVE_DECIMAL: Final[re.Pattern[str]] = re.compile(r"[1-9][0-9]*")
KBCTL_DATA_ERROR_EXIT_CODE_V1: Final[int] = 65
KBCTL_UNAVAILABLE_EXIT_CODE_V1: Final[int] = 69
KBCTL_SOFTWARE_ERROR_EXIT_CODE_V1: Final[int] = 70
KBCTL_CONFIG_ERROR_EXIT_CODE_V1: Final[int] = 78
_KBCTL_FAILURE_EXIT_CODES: Final[frozenset[int]] = frozenset({
    KBCTL_DATA_ERROR_EXIT_CODE_V1,
    KBCTL_UNAVAILABLE_EXIT_CODE_V1,
    KBCTL_SOFTWARE_ERROR_EXIT_CODE_V1,
    KBCTL_CONFIG_ERROR_EXIT_CODE_V1,
})
_ADMINISTRATIVE_COMMAND_HELP: Final[dict[AdministrativeCommandTypeV1, str]] = {
    AdministrativeCommandTypeV1.SPACE_REGISTER: "注册组织私有或平台公共知识空间",
    AdministrativeCommandTypeV1.SPACE_CLOSE: "关闭知识空间并启动受控清理",
    AdministrativeCommandTypeV1.IMPORT_PACKAGE_ACCEPT: "接收已固定清单摘要的资料导入包",
    AdministrativeCommandTypeV1.SOURCE_REVOKE: "永久撤销一个资料来源",
    AdministrativeCommandTypeV1.SOURCE_RECYCLE: "将来源及其全部版本移入回收站",
    AdministrativeCommandTypeV1.SOURCE_RESTORE: "按当前权限与有效期恢复来源",
    AdministrativeCommandTypeV1.MATERIAL_ACCESS_ASSIGN: "为一份材料绑定新的访问规则",
    AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_BUILD: "从服务器当前具备构建资格的资料启动向量索引构建",
    AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_ACTIVATE: "启用已完成索引构建和完整性校验的知识版本",
    AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_DEACTIVATE: "停用当前知识版本",
    AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_DELETE: "删除指定知识版本及其专属资源",
    AdministrativeCommandTypeV1.BUILD_ATTEMPT_CANCEL: "取消指定向量索引构建尝试",
}
KBCTL_ADMINISTRATIVE_COMMANDS_V1: Final[tuple[AdministrativeCommandTypeV1, ...]] = tuple(_ADMINISTRATIVE_COMMAND_HELP)
if set(KBCTL_ADMINISTRATIVE_COMMANDS_V1) != (
    set(ACTIVE_ADMINISTRATIVE_COMMANDS_V1) - SESSION_BOUND_ADMINISTRATIVE_COMMANDS_V1
):
    raise RuntimeError("kbctl 行政命令目录必须精确覆盖当前非会话专属可执行命令")

_INTERNAL_COMMAND_HELP: Final[dict[InternalControlCommandV1, str]] = {
    InternalControlCommandV1.DATABASE_MIGRATE: "使用独立 migrator 凭据安装或核对当前数据库目录",
    InternalControlCommandV1.PROCESS_IMPORT_PACKAGE: "按操作引用处理数据库已受理的一个导入包",
    InternalControlCommandV1.PROCESS_KNOWLEDGE_VERSION_BUILD: "按操作引用构建数据库已受理的一个知识版本",
    InternalControlCommandV1.RUN_DUE: "处理已登记的控制或删除任务并对账结果未知项",
    InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE: "扫描到期访问变化并发布、独立读回和采用已提交的加密记录",
}

if set(_INTERNAL_COMMAND_HELP) != set(InternalControlCommandV1):
    raise RuntimeError("kbctl internal 命令目录必须精确覆盖当前可执行领域命令")


class KbctlExecutionError(RuntimeError):
    """kbctl 统一失败边界；具体 adapter 异常不得穿透到 CLI。"""

    def __init__(
        self,
        failure_code: str,
        *,
        exit_code: int = KBCTL_CONFIG_ERROR_EXIT_CODE_V1,
        diagnostic_error: BaseException | None = None,
    ) -> None:
        """保存稳定失败码、CLI 处置码及可选安全诊断来源，不复制异常正文。

        参数:
            failure_code（str）表示允许公开给调用者的稳定机器码。
            exit_code（int）表示冻结的 sysexits 处置码，只允许数据、不可用、软件和配置错误。
            diagnostic_error（BaseException | None）表示需要写入安全位置记录的原始异常对象。
        """

        if type(exit_code) is not int or exit_code not in _KBCTL_FAILURE_EXIT_CODES:
            raise ValueError("kbctl 失败退出码不在冻结集合")
        if diagnostic_error is not None and not isinstance(diagnostic_error, BaseException):
            raise ValueError("kbctl 诊断来源必须是异常对象")
        super().__init__(failure_code)
        self.failure_code = failure_code
        self.exit_code = exit_code
        self.diagnostic_error = diagnostic_error


class _KbctlArgumentParser(argparse.ArgumentParser):
    """把 argparse 拒绝统一映射为不回显 argv 的领域错误。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """为所有子命令统一提供中文帮助骨架和固定帮助动作。"""

        kwargs["add_help"] = False
        super().__init__(*args, **kwargs)
        self._positionals.title = "位置参数"
        self._optionals.title = "选项"
        self.add_argument("-h", "--help", action="help", help="显示帮助并退出")

    def format_help(self) -> str:
        """将 argparse 固定的 usage 前缀转换为操作者可读的中文。"""

        return super().format_help().replace("usage: ", "用法： ", 1)

    def format_usage(self) -> str:
        """保持直接请求用法时与完整帮助相同的中文前缀。"""

        return super().format_usage().replace("usage: ", "用法： ", 1)

    def error(self, message: str) -> NoReturn:
        """拒绝未知参数且不把误传的 Secret 或路径写入 stderr。"""

        del message
        raise KnowledgeContractError("kbctl 参数不符合固定命令集；请使用对应命令的 --help 查看允许字段")


def parse_kbctl_invocation_v1(arguments: Sequence[str]) -> KbctlInvocationV1:
    """解析完整 kbctl 固定命令集，未知命令和参数无回显地拒绝。

    参数:
        arguments（Sequence[str]）表示去除可执行文件名后的原始命令行参数序列。

    返回:
        KbctlInvocationV1: 与唯一受支持子命令对应的类型化调用对象。
    """

    namespace = _build_parser().parse_args(tuple(arguments))
    route = _namespace_text(namespace, "route")
    if route == "operation":
        if _namespace_text(namespace, "operation_action") != "status":
            raise KnowledgeContractError("operation 只允许 status")
        return OperationStatusInvocationV1(operation_ref=_namespace_text(namespace, "operation_ref"))
    if route == "catalog":
        return ManagementQueryV1(ManagementViewV1(namespace.view), namespace.organization_context_ref,
                                 namespace.space_ref, namespace.subject_ref, namespace.after_ref, namespace.limit,
                                 namespace.content_digest)
    if route == "internal":
        return _parse_internal_invocation(namespace)
    try:
        command = AdministrativeCommandTypeV1(route)
    except ValueError as error:
        raise KnowledgeContractError("kbctl 命令不在冻结集合") from error
    return AdministrativeCommandInvocationV1(request=_build_administrative_request(command, namespace))


def render_operation_status_v1(status: OperationStatusV1) -> str:
    """将只读操作状态呈现为单行稳定 JSON，不包含内部请求摘要。

    参数:
        status（OperationStatusV1）表示已经由应用层核验身份的数据库操作状态。

    返回:
        str: 以换行结束、键序稳定且可直接写入标准输出的 JSON 文本。
    """

    return json.dumps(status.to_json_object(), ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n"


async def execute_kbctl_invocation_v1(
    invocation: KbctlInvocationV1,
    *,
    application_factory: KbctlApplicationFactoryPort,
    launcher: LauncherRuntimeProvider,
    execution_envelope: bool = False,
) -> str:
    """认证已解析路由后，按需执行命令并生成公开结果或私有执行回执。

    参数:
        invocation（KbctlInvocationV1）表示命令行解析得到的类型化路由与字段。
        application_factory（KbctlApplicationFactoryPort）表示按执行与后续观察需求延迟构造应用服务的工厂。
        launcher（LauncherRuntimeProvider）表示从 root 启动器取得可信调用身份和请求绑定的端口。
        execution_envelope（bool）为 True 时要求调用引用、摘要和剩余运行预算，并在该预算内观察相关
            操作、生成私有回执；默认为 False。

    返回:
        str: 以换行结束的稳定 JSON；默认是公开命令结果，启用 execution_envelope 时为包含原公开
            输出、调用身份与后续提示的私有回执。
    """

    import asyncio

    trusted = await launcher.resolve(invocation)
    started = asyncio.get_running_loop().time()
    _validate_launcher_invocation(invocation, trusted)
    if execution_envelope and (trusted.invocation_ref is None or trusted.invocation_digest is None
                               or trusted.remaining_runtime_seconds is None):
        raise KbctlExecutionError("launcher_binding_unavailable")
    related: tuple[str, ...] = ()
    control: KnowledgeControlApplicationPort | None = None
    if isinstance(invocation, DatabaseMigrationInvocationV1):
        binding = trusted.database_migration_binding
        if binding is None:
            raise KbctlExecutionError("launcher_binding_unavailable")
        migration = application_factory.build_database_migration(binding)
        output = _render_database_migration_result(await migration.migrate())
    elif isinstance(invocation, AdministrativeCommandInvocationV1):
        request = trusted.administrative_request
        if request is None:
            raise KbctlExecutionError("launcher_binding_unavailable")
        control = application_factory.build_control()
        status = await control.accept(request, caller_uid=trusted.caller_uid)
        output = render_operation_status_v1(status)
        related = (status.operation_ref,)
    elif isinstance(invocation, ManagementQueryV1):
        result = await application_factory.build_control().read_management_page(invocation)
        output = json.dumps(result.to_json_object(), ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n"
    elif isinstance(invocation, OperationStatusInvocationV1):
        control = application_factory.build_control()
        output = render_operation_status_v1(await control.read_status(invocation.operation_ref))
    elif isinstance(invocation, ImportPackageProcessingInvocationV1):
        import_processing = application_factory.build_import_package_processing()
        status = await import_processing.run(invocation.operation, caller_uid=trusted.caller_uid)
        output, related = render_operation_status_v1(status), (status.operation_ref,)
    elif isinstance(invocation, KnowledgeVersionBuildProcessingInvocationV1):
        build_processing = application_factory.build_knowledge_version_build_processing()
        status = await build_processing.run(invocation.operation, caller_uid=trusted.caller_uid)
        output, related = render_operation_status_v1(status), (status.operation_ref,)
    elif isinstance(invocation, InternalScheduledInvocationV1):
        internal = application_factory.build_internal_control()
        internal_result = await internal.run(invocation, caller_uid=trusted.caller_uid)
        output, related = _render_internal_task_result(internal_result), internal_result.related_operation_refs
        if invocation.command is InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE:
            related = ()
    else:
        raise KbctlExecutionError("launcher_binding_unavailable")
    if not execution_envelope:
        return output
    assert trusted.invocation_ref is not None and trusted.invocation_digest is not None
    assert trusted.remaining_runtime_seconds is not None
    task_types, hint, builds = await _observe_follow_up_v1(
        related, application_factory=application_factory, control=control,
        remaining_seconds=trusted.remaining_runtime_seconds - (asyncio.get_running_loop().time() - started),
    )
    return KbctlExecutionEnvelopeV1(
        trusted.invocation_ref, trusted.invocation_digest, output, task_types, hint, builds,
    ).encode().decode("utf-8")


async def _observe_follow_up_v1(
    references: tuple[str, ...], *, application_factory: KbctlApplicationFactoryPort,
    control: KnowledgeControlApplicationPort | None, remaining_seconds: float,
) -> tuple[tuple[OutboxTaskTypeV1, ...], AccessPublicationHintV1, tuple[str, ...]]:
    """同一有界窗口观察原操作的可执行后续；失败保留已证实提示，由既有计时器恢复。"""
    import asyncio

    if not references:
        return (), AccessPublicationHintV1.NONE, ()
    if remaining_seconds <= 0:
        return (), AccessPublicationHintV1.UNAVAILABLE, ()
    from knowledge_base.domain.governance.control import background_control_units_v1

    allowed = {item.task_type for item in background_control_units_v1()}
    confirmed: set[OutboxTaskTypeV1] = set()
    builds: set[str] = set()
    complete = True
    deadline = asyncio.get_running_loop().time() + min(5.0, max(0.0, remaining_seconds))
    try:
        async with asyncio.timeout_at(deadline):
            reader = control or application_factory.build_control()
            for reference in sorted(set(references)):
                try:
                    follow_up = await reader.read_follow_up(reference)
                    if follow_up.operation_ref != reference:
                        raise ValueError("followup_operation_identity_invalid")
                    confirmed.update(item for item in follow_up.task_types if item in allowed)
                    if follow_up.build_required:
                        builds.add(reference)
                except Exception:
                    complete = False
    except Exception:
        complete = False
    hint = (AccessPublicationHintV1.REQUIRED if OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH in confirmed else
            AccessPublicationHintV1.NONE if complete else AccessPublicationHintV1.UNAVAILABLE)
    return tuple(sorted(confirmed, key=lambda item: item.value)), hint, tuple(sorted(builds))


def render_kbctl_failure_v1(failure_code: str) -> str:
    """输出不含底层异常、路径、主机或 Secret 的稳定失败 JSON。

    参数:
        failure_code（str）表示允许公开给调用者的固定失败分类。

    返回:
        str: 仅含失败分类且以换行结束的稳定 JSON 文本。
    """

    return (
        json.dumps(
            {"failure_code": failure_code},
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        + "\n"
    )


def _validate_launcher_invocation(
    invocation: KbctlInvocationV1,
    trusted: LauncherInvocationV1,
) -> None:
    """拒绝 provider 值不一致及把固定请求文件伪装到只读/内部路由。"""

    if (
        not isinstance(trusted, LauncherInvocationV1)
        or trusted.binding_id != KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_BINDING_ID_V1
    ):
        raise KbctlExecutionError("launcher_binding_unavailable")
    try:
        require_release_selected_knowledge_contract_baseline_v1(trusted.version_baseline)
    except ValueError:
        raise KbctlExecutionError("launcher_binding_unavailable") from None
    try:
        require_caller_uid_v1(trusted.caller_uid)
    except KnowledgeContractError:
        raise KbctlExecutionError("caller_not_permitted") from None
    migration_binding = trusted.database_migration_binding
    if isinstance(invocation, DatabaseMigrationInvocationV1):
        if migration_binding is None or migration_binding.version_baseline != trusted.version_baseline:
            raise KbctlExecutionError("launcher_binding_unavailable")
    elif migration_binding is not None:
        raise KbctlExecutionError("launcher_binding_unavailable")
    if isinstance(invocation, AdministrativeCommandInvocationV1):
        if trusted.canonical_request_path != LAUNCHER_REQUEST_TARGET_V1:
            raise KbctlExecutionError("launcher_binding_unavailable")
        request = trusted.administrative_request
        if request is None or not hmac.compare_digest(
            request.canonical_bytes,
            invocation.request.canonical_bytes,
        ):
            raise KbctlExecutionError("request_digest_conflict")
    elif trusted.canonical_request_path is not None or trusted.administrative_request is not None:
        raise KbctlExecutionError("launcher_binding_unavailable")


def _render_database_migration_result(result: DatabaseMigrationResultV1) -> str:
    """分别呈现结构是否变更、精确结构身份以及已完成的说明同步数量和摘要。"""

    return (
        json.dumps(
            {
                "applied": result.applied,
                "catalog_identity_digest": "sha256:" + result.catalog_identity_digest.hex(),
                "description_digest": "sha256:" + result.description_digest.hex(),
                "description_changed_count": result.description_changed_count,
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        + "\n"
    )


def _render_internal_task_result(result: InternalControlTaskResultV1) -> str:
    """呈现内部任务允许字段的摘要，不暴露一次性任务进程的原始结果记录。"""

    return (
        json.dumps(
            {
                "command": result.command.value,
                "processed_count": result.processed_count,
                "result_digest": "sha256:" + result.result_digest.hex(),
                "worker_failures": [dict(failure) for failure in result.worker_failures],
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        + "\n"
    )


def _build_parser() -> argparse.ArgumentParser:
    """建立不允许缩写、通用载荷或路径输入的完整命令树。"""

    parser = _KbctlArgumentParser(
        prog="kbctl",
        allow_abbrev=False,
        description=(
            "使用固定逐字段命令管理知识空间、资料导入与向量索引版本；"
            "不接受通用 payload、客户端路径或容器启动参数。"
        ),
        epilog="查看某条命令的允许字段：kbctl <命令> --help。internal 命令只供受控 root 启动器调用。",
    )
    routes = parser.add_subparsers(title="可用命令", dest="route", required=True, metavar="<命令>")
    # 资料使用确认依赖工作台会话，不为本机 CLI 增加任意账户身份参数。
    for administrative_command, administrative_summary in _ADMINISTRATIVE_COMMAND_HELP.items():
        administrative_parser = routes.add_parser(
            administrative_command.value,
            allow_abbrev=False,
            help=administrative_summary,
            description=administrative_summary,
        )
        _add_administrative_arguments(administrative_parser, administrative_command)

    catalog = routes.add_parser("catalog", allow_abbrev=False, help="分页读取当前知识目录")
    catalog.add_argument("view", choices=tuple(item.value for item in ManagementViewV1))
    catalog.add_argument("--organization-context-ref", required=True)
    catalog.add_argument("--space-ref")
    catalog.add_argument("--subject-ref")
    catalog.add_argument("--after-ref")
    catalog.add_argument("--limit", type=int, default=50)
    catalog.add_argument("--content-digest")

    operation_summary = "只读查询已受理操作的当前状态"
    operation = routes.add_parser(
        "operation",
        allow_abbrev=False,
        help=operation_summary,
        description=operation_summary,
    )
    operation_actions = operation.add_subparsers(
        title="只读动作",
        dest="operation_action",
        required=True,
        metavar="<动作>",
    )
    operation_status = operation_actions.add_parser(
        "status",
        allow_abbrev=False,
        help="重新读取一条既有操作",
        description="重新读取一条既有操作；不会创建操作或改变状态。",
    )
    operation_status.add_argument(
        "--operation-ref",
        required=True,
        metavar="UUIDv7",
        help="需要查询的操作引用",
    )

    internal_summary = "执行只供受控 root 启动器调用的内部维护命令"
    internal = routes.add_parser(
        "internal",
        allow_abbrev=False,
        help=internal_summary,
        description=internal_summary,
    )
    internal_actions = internal.add_subparsers(
        title="内部命令",
        dest="internal_action",
        required=True,
        metavar="<内部命令>",
    )
    for internal_command, internal_summary_text in _INTERNAL_COMMAND_HELP.items():
        internal_parser = internal_actions.add_parser(
            internal_command.value,
            allow_abbrev=False,
            help=internal_summary_text,
            description=internal_summary_text,
        )
        _add_internal_arguments(internal_parser, internal_command)
    return parser


def _add_internal_arguments(
    parser: argparse.ArgumentParser,
    command: InternalControlCommandV1,
) -> None:
    """从唯一内部命令目录为当前动作登记其专属参数形状。"""

    if command in {
        InternalControlCommandV1.DATABASE_MIGRATE,
        InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE,
    }:
        return
    if command is InternalControlCommandV1.PROCESS_IMPORT_PACKAGE:
        parser.add_argument(
            "--operation-ref",
            required=True,
            metavar="UUIDv7",
            help="数据库已受理且关联到唯一清单摘要的操作引用",
        )
        return
    if command is InternalControlCommandV1.PROCESS_KNOWLEDGE_VERSION_BUILD:
        parser.add_argument(
            "--operation-ref",
            required=True,
            metavar="UUIDv7",
            help="数据库已受理且只由服务端形成构建身份的操作引用",
        )
        return
    if command is InternalControlCommandV1.RUN_DUE:
        parser.add_argument(
            "--task-set",
            required=True,
            choices=tuple(task_set.value for task_set in InternalDueTaskSetV1),
            metavar="TASK_SET",
            help="选择一个已登记的固定到期任务集合",
        )
        parser.add_argument(
            "--reconcile-result-unknown",
            action="store_true",
            required=True,
            help="同时对账处于 result_unknown 的既有任务",
        )
        return
    raise RuntimeError("kbctl internal 命令缺少参数登记实现")


def _add_administrative_arguments(
    parser: argparse.ArgumentParser,
    command: AdministrativeCommandTypeV1,
) -> None:
    """为每个固定命令只登记该动作允许接收的字段。"""

    parser.add_argument(
        "--operation-ref",
        required=True,
        metavar="UUIDv7",
        help="本次操作引用；同一请求重试必须复用同一值",
    )
    if command is not AdministrativeCommandTypeV1.SPACE_REGISTER:
        parser.add_argument("--space-ref", required=True, metavar="UUIDv7", help="目标知识空间引用")
        parser.add_argument(
            "--expected-access-revision",
            required=True,
            type=_parse_uint64_decimal,
            metavar="UINT64",
            help="调用方预期的当前空间访问修订号",
        )

    if command is AdministrativeCommandTypeV1.SPACE_REGISTER:
        parser.add_argument(
            "--audience-kind",
            required=True,
            choices=tuple(item.value for item in KnowledgeAudienceKindV1),
            metavar="AUDIENCE_KIND",
            help="空间受众类型：organization_private 或 platform_public",
        )
        parser.add_argument(
            "--organization-context-ref",
            metavar="ORGANIZATION_REF",
            help="组织私有空间所属组织引用；平台公共空间省略",
        )
        parser.add_argument(
            "--use-context",
            required=True,
            metavar="USE_CONTEXT",
            help="空间用途标识；必须属于部署产品的支持集合",
        )
    elif command is AdministrativeCommandTypeV1.IMPORT_PACKAGE_ACCEPT:
        parser.add_argument(
            "--manifest-digest",
            required=True,
            metavar="SHA256",
            help="固定导入箱内规范清单的 SHA-256 摘要",
        )
    elif command in {AdministrativeCommandTypeV1.SOURCE_REVOKE, AdministrativeCommandTypeV1.SOURCE_RECYCLE,
                     AdministrativeCommandTypeV1.SOURCE_RESTORE}:
        parser.add_argument("--source-ref", required=True, metavar="UUIDv7", help="整份逻辑资料的来源引用")
    elif command is AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_BUILD:
        parser.add_argument(
            "--build-scope", required=True, choices=("document", "space"),
            help="document 用于单文档诊断；space 用于整空间发布候选",
        )
        parser.add_argument(
            "--review-source", action="append", required=True, metavar="VERSION_UUID:none|CONFLICT_UUID",
            help="按版本引用排序逐项声明完整来源治理评审；none 表示明确审查无冲突",
        )
    elif command is AdministrativeCommandTypeV1.MATERIAL_ACCESS_ASSIGN:
        parser.add_argument("--material-ref", required=True, metavar="UUIDv7", help="需要调整访问规则的材料引用")
        parser.add_argument("--acl-policy-ref", required=True, metavar="UUIDv7", help="目标访问规则引用")
        parser.add_argument(
            "--acl-policy-version",
            required=True,
            type=_parse_uint64_decimal,
            metavar="UINT64",
            help="目标访问规则版本",
        )
    elif command in {
        AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_ACTIVATE,
        AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_DEACTIVATE,
        AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_DELETE,
    }:
        parser.add_argument(
            "--knowledge-version-ref",
            required=True,
            metavar="UUIDv7",
            help="目标知识版本引用",
        )
        parser.add_argument(
            "--expected-version-revision",
            required=True,
            type=_parse_uint64_decimal,
            metavar="UINT64",
            help="调用方预期的当前知识版本修订号",
        )
        if command is AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_ACTIVATE:
            parser.add_argument("--expected-active-version-ref", metavar="UUIDv7",
                                help="用户确认将被替换的活动版本；省略表示当前没有活动版本")
    elif command is AdministrativeCommandTypeV1.BUILD_ATTEMPT_CANCEL:
        parser.add_argument("--attempt-ref", required=True, metavar="UUIDv7", help="需要取消的索引构建尝试引用")


def _build_administrative_request(
    command: AdministrativeCommandTypeV1,
    namespace: argparse.Namespace,
) -> AdministrativeCommandRequestV1:
    """把 argparse 的固定字段逐项转换为严格领域 payload。"""

    payload = _build_payload(command, namespace)
    scoped = command is not AdministrativeCommandTypeV1.SPACE_REGISTER
    return AdministrativeCommandRequestV1(
        operation_ref=_namespace_text(namespace, "operation_ref"),
        command_type=command,
        space_ref=_namespace_text(namespace, "space_ref") if scoped else None,
        expected_access_revision=_namespace_int(namespace, "expected_access_revision") if scoped else None,
        payload=payload,
    )


def _build_payload(  # noqa: PLR0911 - 冻结命令必须保持逐类型显式构造
    command: AdministrativeCommandTypeV1,
    namespace: argparse.Namespace,
) -> AdministrativeCommandPayloadV1:
    """逐命令构造独立 payload，避免 Mapping 或反射式字段透传。"""

    if command is AdministrativeCommandTypeV1.SPACE_REGISTER:
        return SpaceRegisterPayloadV1(
            audience_kind=KnowledgeAudienceKindV1(_namespace_text(namespace, "audience_kind")),
            organization_context_ref=_namespace_optional_text(namespace, "organization_context_ref"),
            use_context=_namespace_text(namespace, "use_context"),
        )
    if command is AdministrativeCommandTypeV1.SPACE_CLOSE:
        return SpaceClosePayloadV1()
    if command is AdministrativeCommandTypeV1.IMPORT_PACKAGE_ACCEPT:
        return ImportPackageAcceptPayloadV1(manifest_digest=_namespace_text(namespace, "manifest_digest"))
    if command in {AdministrativeCommandTypeV1.SOURCE_REVOKE, AdministrativeCommandTypeV1.SOURCE_RECYCLE,
                   AdministrativeCommandTypeV1.SOURCE_RESTORE}:
        return SourceReferencePayloadV1(source_ref=_namespace_text(namespace, "source_ref"))
    if command is AdministrativeCommandTypeV1.MATERIAL_ACCESS_ASSIGN:
        return MaterialAccessAssignPayloadV1(
            material_ref=_namespace_text(namespace, "material_ref"),
            acl_policy_ref=_namespace_text(namespace, "acl_policy_ref"),
            acl_policy_version=_namespace_int(namespace, "acl_policy_version"),
        )
    if command is AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_BUILD:
        raw_reviews = namespace.review_source
        if not isinstance(raw_reviews, list) or any(not isinstance(value, str) for value in raw_reviews):
            raise KnowledgeContractError("来源治理评审参数无效")
        reviews: list[SourceGovernanceReviewItemV1] = []
        for value in raw_reviews:
            parts = value.split(":")
            if len(parts) != 2:
                raise KnowledgeContractError("来源治理评审必须为 VERSION_UUID:none|CONFLICT_UUID")
            reviews.append(SourceGovernanceReviewItemV1(parts[0], None if parts[1] == "none" else parts[1]))
        return KnowledgeVersionBuildPayloadV1(
            _namespace_text(namespace, "build_scope"), tuple(reviews),
        )
    if command is AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_ACTIVATE:
        return KnowledgeVersionActivatePayloadV1(
            knowledge_version_ref=_namespace_text(namespace, "knowledge_version_ref"),
            expected_version_revision=_namespace_int(namespace, "expected_version_revision"),
            expected_active_knowledge_version_ref=getattr(namespace, "expected_active_version_ref", None),
        )
    if command is AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_DEACTIVATE:
        return KnowledgeVersionDeactivatePayloadV1(
            knowledge_version_ref=_namespace_text(namespace, "knowledge_version_ref"),
            expected_version_revision=_namespace_int(namespace, "expected_version_revision"),
        )
    if command is AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_DELETE:
        return KnowledgeVersionDeletePayloadV1(
            knowledge_version_ref=_namespace_text(namespace, "knowledge_version_ref"),
            expected_version_revision=_namespace_int(namespace, "expected_version_revision"),
        )
    if command is AdministrativeCommandTypeV1.BUILD_ATTEMPT_CANCEL:
        return BuildAttemptCancelPayloadV1(attempt_ref=_namespace_text(namespace, "attempt_ref"))
    raise KnowledgeContractError("命令没有登记固定 payload DTO")


def _parse_internal_invocation(
    namespace: argparse.Namespace,
) -> (
    DatabaseMigrationInvocationV1
    | ImportPackageProcessingInvocationV1
    | KnowledgeVersionBuildProcessingInvocationV1
    | InternalScheduledInvocationV1
):
    """把 internal 子命令限制为机器锁登记的精确类型化路由。"""

    action = _namespace_text(namespace, "internal_action")
    try:
        command = InternalControlCommandV1(action)
    except ValueError as error:
        raise KnowledgeContractError("internal 命令不在冻结集合") from error
    if command is InternalControlCommandV1.DATABASE_MIGRATE:
        return DatabaseMigrationInvocationV1()
    if command is InternalControlCommandV1.PROCESS_IMPORT_PACKAGE:
        return ImportPackageProcessingInvocationV1(
            operation=ImportPackageProcessingRequestV1(
                operation_ref=_namespace_text(namespace, "operation_ref"),
            )
        )
    if command is InternalControlCommandV1.PROCESS_KNOWLEDGE_VERSION_BUILD:
        return KnowledgeVersionBuildProcessingInvocationV1(
            operation=KnowledgeVersionBuildProcessingRequestV1(
                operation_ref=_namespace_text(namespace, "operation_ref"),
            )
        )
    if command is InternalControlCommandV1.RUN_DUE:
        try:
            task_set = InternalDueTaskSetV1(_namespace_text(namespace, "task_set"))
        except ValueError as error:
            raise KnowledgeContractError("run-due task-set 与冻结合同不一致") from error
        return InternalScheduledInvocationV1(command=command, task_set=task_set)
    if command in {
        InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE,
    }:
        return InternalScheduledInvocationV1(command=command)
    raise KnowledgeContractError("internal 命令尚无完整生产执行链")


def _parse_uint64_decimal(value: str) -> int:
    """解析无前导零的正 uint64，拒绝符号和现场宽松格式。"""

    if _POSITIVE_DECIMAL.fullmatch(value) is None:
        raise argparse.ArgumentTypeError("必须为无前导零的正十进制 uint64")
    parsed = int(value)
    if parsed > _MAX_UINT64:
        raise argparse.ArgumentTypeError("uint64 超出范围")
    return parsed


def _namespace_text(namespace: argparse.Namespace, field_name: str) -> str:
    """读取 argparse 已登记的必填文本并拒绝内部形状值不一致。"""

    value = getattr(namespace, field_name, None)
    if not isinstance(value, str):
        raise KnowledgeContractError(f"kbctl 缺少字段 {field_name}")
    return value


def _namespace_optional_text(namespace: argparse.Namespace, field_name: str) -> str | None:
    """读取允许为空的单个文本字段。"""

    value = getattr(namespace, field_name, None)
    if value is None or isinstance(value, str):
        return value
    raise KnowledgeContractError(f"kbctl 字段 {field_name} 类型无效")


def _namespace_int(namespace: argparse.Namespace, field_name: str) -> int:
    """读取已由固定 argparse 类型函数验证的整数。"""

    value = getattr(namespace, field_name, None)
    if type(value) is not int:
        raise KnowledgeContractError(f"kbctl 缺少字段 {field_name}")
    return value
