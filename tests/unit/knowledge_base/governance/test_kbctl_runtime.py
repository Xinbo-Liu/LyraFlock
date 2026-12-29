"""验证 kbctl 执行层只信任 composition 注入的 launcher 调用身份字段。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Never, cast

import pytest

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_KBCTL_UID_V1,
    KNOWLEDGE_MAINTENANCE_UID_V1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base import composition
from knowledge_base.adapters.execution.one_shot_runtime import PosixOneShotTaskRuntimeV1
from knowledge_base.adapters.postgres.control import (
    PostgresControlOperationRepository,
)
from knowledge_base.adapters.postgres.outbox import (
    PostgresOutboxTaskRepository,
)
from knowledge_base.application.control import kbctl_runtime as runtime
from knowledge_base.application.control.continuation import operation_continuation_plan_v1
from knowledge_base.application.control.database_migration import (
    KnowledgeDatabaseMigrationService,
)
from knowledge_base.application.control.internal_tasks import (
    KnowledgeInternalControlService,
)
from knowledge_base.application.control.kbctl_runtime import (
    KBCTL_ADMINISTRATIVE_COMMANDS_V1,
    KBCTL_CONFIG_ERROR_EXIT_CODE_V1,
    KBCTL_DATA_ERROR_EXIT_CODE_V1,
    KBCTL_SOFTWARE_ERROR_EXIT_CODE_V1,
    KBCTL_UNAVAILABLE_EXIT_CODE_V1,
    KbctlExecutionError,
    execute_kbctl_invocation_v1,
    parse_kbctl_invocation_v1,
)
from knowledge_base.application.control.local_launcher import build_local_command_plan_v1
from knowledge_base.application.control.operations import (
    KnowledgeControlService,
)
from knowledge_base.application.control.outbox_scheduler import (
    InternalControlScheduler,
)
from knowledge_base.cli.kbctl import main
from knowledge_base.composition import (
    ProductionControlRuntimeV1,
    ProductionKbctlApplicationFactoryV1,
    build_kbctl_application_factory_v1,
    build_production_control_runtime_v1,
)
from knowledge_base.domain.execution import local_launcher as launcher_domain
from knowledge_base.domain.execution.execution_output import AccessPublicationHintV1, KbctlExecutionEnvelopeV1
from knowledge_base.domain.execution.local_launcher import (
    LauncherContextV1,
    LocalLauncherFailure,
)
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.foundation import version as version_contract
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.governance.control import (
    ACTIVE_ADMINISTRATIVE_COMMANDS_V1,
    SESSION_BOUND_ADMINISTRATIVE_COMMANDS_V1,
    AdministrativeCommandInvocationV1,
    AdministrativeCommandRequestV1,
    AdministrativeCommandTypeV1,
    BackupCreatePayloadV1,
    DatabaseMigrationBindingV1,
    DatabaseMigrationResultV1,
    InternalControlCommandV1,
    InternalControlTaskResultV1,
    InternalDueTaskSetV1,
    InternalScheduledInvocationV1,
    KbctlInvocationV1,
    LauncherInvocationV1,
    OperationCommandTypeV1,
    OperationFollowUpV1,
    OperationStateV1,
    OperationStatusDetailV1,
    OperationStatusV1,
    SpaceClosePayloadV1,
)
from knowledge_base.domain.governance.management import ManagementQueryV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.management_catalog import ManagementCatalogV1
from knowledge_base.domain.governance.operation_continuation import OperationContinuationPlanV1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.ports.control import (
    KbctlApplicationFactoryPort,
    LauncherRuntimeProvider,
)
from runtime_control.docker import DockerTmpfsTargetV1
from tests.unit.knowledge_base._version_test_support import (
    FOREIGN_DOCUMENT_VERSION,
    make_knowledge_contract_baseline,
)
from tests.unit.knowledge_base.governance._kbctl_runtime_test_support import (
    _BASELINE,
    _OPERATION_REF,
    _SHA_A,
    _SHA_B,
    _production_identity,
)


async def _execute_arguments(
    arguments: tuple[str, ...],
    *,
    application_factory: KbctlApplicationFactoryPort,
    launcher: LauncherRuntimeProvider,
) -> str:
    """通过公开解析器和已解析调用入口执行测试请求。"""

    return await execute_kbctl_invocation_v1(
        parse_kbctl_invocation_v1(arguments),
        application_factory=application_factory,
        launcher=launcher,
    )


_OTHER_OPERATION_REF = "018f0a12-3457-7abc-8123-456789abcdef"
_OUTBOX_REF = "018f0a12-3458-7abc-8123-456789abcdef"
_BACKUP_SET_REF = "018f0a12-3459-7abc-8123-456789abcdef"
_DIGEST = b"d" * 32
_SERVICE_ENDPOINTS = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)


@pytest.fixture
def real_release_selection() -> None:
    """标记必须消费仓库真实发布选择、不得由通用测试夹具替换的用例。"""


@pytest.fixture(autouse=True)
def _select_current_release_contract(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """其余用例以中性合同样本作为隔离的发布选择。"""

    if "real_release_selection" in request.fixturenames:
        return
    monkeypatch.setattr(
        version_contract,
        "selected_knowledge_base_contract_version_v1",
        lambda: _BASELINE.document_version,
    )


def test_kbctl_exit_codes_follow_sysexits_categories() -> None:
    """数据、不可用、内部错误与配置错误采用约定的 sysexits 分类。"""

    assert (
        KBCTL_DATA_ERROR_EXIT_CODE_V1,
        KBCTL_UNAVAILABLE_EXIT_CODE_V1,
        KBCTL_SOFTWARE_ERROR_EXIT_CODE_V1,
        KBCTL_CONFIG_ERROR_EXIT_CODE_V1,
    ) == (65, 69, 70, 78)


def _migration_binding(
    baseline: KnowledgeContractBaselineV1 = _BASELINE,
) -> DatabaseMigrationBindingV1:
    """构造测试迁移应用必须回带的同一冻结调用身份。"""

    return DatabaseMigrationBindingV1(
        version_baseline=baseline,
        migration_artifact_version="v0.0.3",
        migration_filename="baseline.sql",
        ddl_sha256="sha256:" + "c" * 64,
        locked_catalog_identity_digest=_DIGEST,
        launcher_binding_record_digest=_SHA_A,
        project_image_verification_record_digest=_SHA_B,
        project_image_manifest_digest="sha256:" + "f" * 64,
    )


def _backup_request(operation_ref: str = _OPERATION_REF) -> AdministrativeCommandRequestV1:
    """构造固定无 payload 备份请求。"""

    return AdministrativeCommandRequestV1(
        operation_ref=operation_ref,
        command_type=AdministrativeCommandTypeV1.BACKUP_CREATE,
        space_ref=None,
        expected_access_revision=None,
        payload=BackupCreatePayloadV1(),
    )


def _active_request(operation_ref: str = _OPERATION_REF) -> AdministrativeCommandRequestV1:
    """构造当前可执行的空间关闭请求。"""

    return AdministrativeCommandRequestV1(
        operation_ref=operation_ref,
        command_type=AdministrativeCommandTypeV1.SPACE_CLOSE,
        space_ref=_BACKUP_SET_REF,
        expected_access_revision=7,
        payload=SpaceClosePayloadV1(),
    )


def _active_arguments(operation_ref: str = _OPERATION_REF) -> tuple[str, ...]:
    return (
        "space.close.v1",
        "--operation-ref",
        operation_ref,
        "--space-ref",
        _BACKUP_SET_REF,
        "--expected-access-revision",
        "7",
    )


def _status() -> OperationStatusV1:
    """构造可稳定渲染的全局备份操作状态。"""

    return OperationStatusV1(
        operation_ref=_OPERATION_REF,
        space_ref=None,
        command_type=OperationCommandTypeV1.BACKUP_CREATE,
        state=OperationStateV1.ACCEPTED,
        result_digest=None,
        failure_code=None,
        accepted_at=datetime(2026, 8, 29, 8, 0, tzinfo=UTC),
        completed_at=None,
        status_detail=OperationStatusDetailV1(
            {
                "progress": {"phase": "queued", "needs_refresh": True, "next_action": "wait",
                    "next_attempt_at": None, "reason_code": None, "evaluation_run_ref": None, "task_types": []},
                "backup_set": {
                    "backup_set_ref": _BACKUP_SET_REF,
                    "state": "creating",
                },
            }
        ),
        observed_at=datetime(2026, 8, 29, 8, 1, tzinfo=UTC),
    )


class _Control:
    """记录 CLI 对控制应用的调用。"""

    async def read_follow_up(self, operation_ref: str) -> OperationFollowUpV1:
        """默认夹具没有可执行后续；具体唤醒用例显式提供事实。"""
        return OperationFollowUpV1(operation_ref, (), False)

    def __init__(self) -> None:
        self.accept_calls: list[tuple[AdministrativeCommandRequestV1, int]] = []
        self.read_calls: list[str] = []

    def plan_continuation(
        self, status: OperationStatusV1, *, follow_up: OperationFollowUpV1 | None = None,
    ) -> OperationContinuationPlanV1:
        """替身只记录 I/O，接续资格仍使用控制用例的唯一纯函数。"""
        return operation_continuation_plan_v1(status, follow_up=follow_up)

    async def accept(
        self,
        request: AdministrativeCommandRequestV1,
        *,
        caller_uid: int,
        authority: ManagementAccessContextV1 | None = None,
    ) -> OperationStatusV1:
        assert authority is None
        self.accept_calls.append((request, caller_uid))
        return _status()

    async def read_management_page(self, query: ManagementQueryV1) -> ManagementCatalogV1:
        raise AssertionError(f"普通控制测试不得读取管理目录: {query.view.value}")

    async def read_status(
        self, operation_ref: str, *, authority: ManagementAccessContextV1 | None = None,
    ) -> OperationStatusV1:
        assert authority is None
        self.read_calls.append(operation_ref)
        return _status()


class _Migration:
    """记录独立迁移是否执行。"""

    def __init__(self) -> None:
        self.calls = 0
        self.binding = _migration_binding()

    async def migrate(self) -> DatabaseMigrationResultV1:
        self.calls += 1
        return DatabaseMigrationResultV1(
            binding=self.binding,
            applied=False,
            catalog_identity_digest=_DIGEST,
                   description_digest=b"d" * 32,
                   description_changed_count=3,
        )


class _Internal:
    """记录内部固定调用与可信 UID。"""

    def __init__(self) -> None:
        self.calls: list[tuple[InternalScheduledInvocationV1, int]] = []

    async def run(
        self,
        invocation: InternalScheduledInvocationV1,
        *,
        caller_uid: int,
    ) -> InternalControlTaskResultV1:
        self.calls.append((invocation, caller_uid))
        return InternalControlTaskResultV1(
            command=invocation.command,
            processed_count=0,
            result_digest=_DIGEST,
        )


class _Launcher:
    """模拟认证完成后由组合根注入的 launcher provider。"""

    def __init__(self, trusted: LauncherInvocationV1) -> None:
        self.trusted = trusted
        self.calls: list[KbctlInvocationV1] = []

    async def resolve(self, invocation: KbctlInvocationV1) -> LauncherInvocationV1:
        self.calls.append(invocation)
        return self.trusted


class _ApplicationFactory:
    """记录 CLI 实际选择的唯一应用构造分支。"""

    def __init__(self) -> None:
        self.control = _Control()
        self.migration = _Migration()
        self.internal = _Internal()
        self.build_calls: list[str] = []
        self.migration_bindings: list[DatabaseMigrationBindingV1] = []

    def build_control(self) -> _Control:
        self.build_calls.append("control")
        return self.control

    def build_database_migration(self, binding: DatabaseMigrationBindingV1) -> _Migration:
        self.build_calls.append("database-migration")
        self.migration_bindings.append(binding)
        self.migration.binding = binding
        return self.migration

    def build_internal_control(self) -> _Internal:
        self.build_calls.append("internal-control")
        return self.internal

    def build_import_package_processing(self) -> Never:
        raise AssertionError("普通控制测试不得构造资料导入父任务")

    def build_knowledge_version_build_processing(self) -> Never:
        raise AssertionError("普通控制测试不得构造知识版本构建任务")


def test_production_run_parses_valid_arguments_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """生产组合只解析一次 argv，并把同一 DTO 下传到执行层。"""

    arguments = ("operation", "status", "--operation-ref", _OPERATION_REF)
    application_factory = _ApplicationFactory()
    launcher = _Launcher(
        LauncherInvocationV1("knowledge-local-command-launcher", KNOWLEDGE_KBCTL_UID_V1, None, None, _BASELINE, None)
    )
    parse_calls: list[tuple[str, ...]] = []
    original_parse = parse_kbctl_invocation_v1

    def record_parse(selected_arguments: tuple[str, ...]) -> KbctlInvocationV1:
        parse_calls.append(selected_arguments)
        return original_parse(selected_arguments)

    monkeypatch.setattr(composition, "parse_kbctl_invocation_v1", record_parse)
    monkeypatch.setattr(composition, "build_kbctl_application_factory_v1", lambda: application_factory)

    launcher_factory_calls: list[None] = []

    def build_launcher() -> _Launcher:
        launcher_factory_calls.append(None)
        return launcher

    output = asyncio.run(composition.run_kbctl_v1(arguments, launcher_factory=build_launcher))

    assert json.loads(output)["operation_ref"] == _OPERATION_REF
    assert parse_calls == [arguments]
    assert launcher_factory_calls == [None]
    assert len(launcher.calls) == 1
    assert application_factory.build_calls == ["control"]


def test_administrative_host_plan_serializes_request_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一冻结行政请求形成计划时只能生成一次规范字节。"""

    canonical_calls: list[None] = []
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    canonical_property = cast(property, AdministrativeCommandRequestV1.__dict__["canonical_bytes"])
    original_getter = canonical_property.fget
    assert original_getter is not None

    def record_canonical(request: AdministrativeCommandRequestV1) -> bytes:
        canonical_calls.append(None)
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        return cast(bytes, original_getter(request))

    monkeypatch.setattr(
        AdministrativeCommandRequestV1,
        "canonical_bytes",
        property(record_canonical),
    )

    plan = build_local_command_plan_v1(_active_arguments())

    assert plan.administrative_request_bytes is not None
    assert canonical_calls == [None]


def test_launcher_context_parse_reuses_its_canonical_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """解析同一冻结 context 只形成一次 body 摘要和一次完整规范字节。"""

    context, _baseline = _production_identity()
    payload = context.canonical_bytes
    canonical_calls: list[None] = []
    # 负向类型测试：刻意注入不满足静态接口的运行时输入以验证拒绝边界。
    original_canonical = launcher_domain.canonical_json_bytes_v1  # type: ignore[attr-defined]

    def record_canonical(value: Mapping[str, object]) -> bytes:
        canonical_calls.append(None)
        return original_canonical(value)

    monkeypatch.setattr(launcher_domain, "canonical_json_bytes_v1", record_canonical)

    parsed = launcher_domain.parse_launcher_context_v1(payload)
    parse_calls = tuple(canonical_calls)
    assert parsed == context
    assert len(parse_calls) == 2

    assert parsed.record_digest == context.record_digest
    assert parsed.canonical_bytes == payload
    assert tuple(canonical_calls) == parse_calls


def test_production_run_rejects_invalid_arguments_before_runtime_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非法 argv 在应用工厂或 launcher provider 被调用前失败。"""

    factory_calls: list[None] = []
    launcher = _Launcher(
        LauncherInvocationV1("knowledge-local-command-launcher", KNOWLEDGE_KBCTL_UID_V1, None, None, _BASELINE, None)
    )

    def build_factory() -> _ApplicationFactory:
        factory_calls.append(None)
        return _ApplicationFactory()

    launcher_factory_calls: list[None] = []

    def build_launcher() -> _Launcher:
        launcher_factory_calls.append(None)
        return launcher

    monkeypatch.setattr(composition, "build_kbctl_application_factory_v1", build_factory)

    with pytest.raises(KbctlExecutionError, match="control_contract_invalid") as raised:
        asyncio.run(composition.run_kbctl_v1(("unknown-command",), launcher_factory=build_launcher))

    assert raised.value.exit_code == KBCTL_DATA_ERROR_EXIT_CODE_V1
    assert factory_calls == []
    assert launcher_factory_calls == []
    assert launcher.calls == []


def test_top_level_help_keeps_workbench_identity_actions_out_of_cli(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """本机命令保持可发现，但不能通过 CLI 提供工作台的任意操作者身份。"""

    with pytest.raises(SystemExit) as raised:
        main(("--help",))

    captured = capsys.readouterr()
    assert raised.value.code == 0
    assert captured.err == ""
    assert captured.out.startswith("用法： kbctl ")
    assert "选项:" in captured.out
    assert "显示帮助并退出" in captured.out
    assert "usage:" not in captured.out
    assert "options:" not in captured.out
    assert set(KBCTL_ADMINISTRATIVE_COMMANDS_V1) == (
        set(ACTIVE_ADMINISTRATIVE_COMMANDS_V1) - SESSION_BOUND_ADMINISTRATIVE_COMMANDS_V1
    )
    for administrative_command in KBCTL_ADMINISTRATIVE_COMMANDS_V1:
        assert administrative_command.value in captured.out
    unavailable_commands = (
        SESSION_BOUND_ADMINISTRATIVE_COMMANDS_V1
        | (set(AdministrativeCommandTypeV1) - set(ACTIVE_ADMINISTRATIVE_COMMANDS_V1))
    )
    for administrative_command in unavailable_commands:
        assert administrative_command.value not in captured.out
    assert "internal" in captured.out
    assert "kbctl <命令> --help" in captured.out

    with pytest.raises(SystemExit) as raised:
        main(("internal", "--help"))

    captured = capsys.readouterr()
    assert raised.value.code == 0
    assert captured.err == ""
    assert captured.out.startswith("用法： kbctl internal ")
    assert "选项:" in captured.out
    assert "显示帮助并退出" in captured.out
    for internal_command in InternalControlCommandV1:
        assert internal_command.value in captured.out
    for unavailable_command in (
        "backup-due",
        "backup-retention-due",
        "backup-verify-due",
    ):
        assert unavailable_command not in captured.out


@pytest.mark.parametrize(
    ("arguments", "expected_summary", "expected_argument"),
    (
        (
            (AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_BUILD.value, "--help"),
            "从服务器当前具备构建资格的资料启动向量索引构建",
            "--operation-ref UUIDv7",
        ),
        (
            ("operation", "status", "--help"),
            "不会创建操作或改变状态",
            "--operation-ref UUIDv7",
        ),
        (
            ("internal", InternalControlCommandV1.PROCESS_IMPORT_PACKAGE.value, "--help"),
            "按操作引用处理数据库已受理的一个导入包",
            "数据库已受理且关联到唯一清单摘要的操作引用",
        ),
    ),
)
def test_subcommand_help_explains_effect_and_reference_shape(
    arguments: tuple[str, ...],
    expected_summary: str,
    expected_argument: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """操作者可在不执行应用或 launcher 的情况下理解命令效果和引用格式。"""

    with pytest.raises(SystemExit) as raised:
        main(arguments)

    captured = capsys.readouterr()
    assert raised.value.code == 0
    assert captured.err == ""
    assert expected_summary in captured.out
    assert expected_argument in captured.out


def test_parser_error_guides_to_help_without_echoing_rejected_value() -> None:
    """参数拒绝只给出固定帮助入口，不回显可能包含 Secret 或路径的值。"""

    rejected_value = "must-not-appear-in-parser-error"
    with pytest.raises(KnowledgeContractError) as raised:
        parse_kbctl_invocation_v1(("internal", "database-migrate", "--password", rejected_value))

    message = str(raised.value)
    assert message == "kbctl 参数不符合固定命令集；请使用对应命令的 --help 查看允许字段"
    assert rejected_value not in message


def test_external_command_uses_only_fixed_file_request_and_trusted_uid() -> None:
    """argv 只能校验类型，实际受理对象来自固定请求文件的 launcher 结果。"""

    arguments = _active_arguments()
    invocation = parse_kbctl_invocation_v1(arguments)
    assert isinstance(invocation, AdministrativeCommandInvocationV1)
    request = invocation.request
    application_factory = _ApplicationFactory()
    control = application_factory.control
    launcher = _Launcher(
        LauncherInvocationV1(
            binding_id="knowledge-local-command-launcher",
            caller_uid=KNOWLEDGE_KBCTL_UID_V1,
            canonical_request_path=PurePosixPath("/run/lyraflock-kb/request.json"),
            administrative_request=request,
            version_baseline=_BASELINE,
            database_migration_binding=None,
        )
    )

    output = asyncio.run(
        _execute_arguments(
            arguments,
            application_factory=application_factory,
            launcher=launcher,
        )
    )

    assert '"operation_ref":"018f0a12-3456-7abc-8123-456789abcdef"' in output
    assert control.accept_calls == [(request, KNOWLEDGE_KBCTL_UID_V1)]
    assert application_factory.build_calls == ["control"]


@pytest.mark.parametrize(
    "trusted",
    (
        LauncherInvocationV1(
            "wrong-binding",
            KNOWLEDGE_KBCTL_UID_V1,
            PurePosixPath("/run/lyraflock-kb/request.json"),
            _active_request(),
            _BASELINE,
            None,
        ),
        LauncherInvocationV1(
            "knowledge-local-command-launcher",
            KNOWLEDGE_KBCTL_UID_V1,
            PurePosixPath("/tmp/request.json"),
            _active_request(),
            _BASELINE,
            None,
        ),
        LauncherInvocationV1(
            "knowledge-local-command-launcher",
            -1,
            PurePosixPath("/run/lyraflock-kb/request.json"),
            _active_request(),
            _BASELINE,
            None,
        ),
    ),
    ids=("binding", "path", "uid"),
)
def test_external_command_rejects_launcher_binding_path_or_uid_mismatch(
    trusted: LauncherInvocationV1,
) -> None:
    """绑定、固定文件位置或可信 UID 任一值不一致都不能进入控制应用。"""

    application_factory = _ApplicationFactory()
    control = application_factory.control
    with pytest.raises(KbctlExecutionError):
        asyncio.run(
            _execute_arguments(
                _active_arguments(),
                application_factory=application_factory,
                launcher=_Launcher(trusted),
            )
        )
    assert control.accept_calls == []
    assert application_factory.build_calls == []


def test_external_command_rejects_request_file_argv_digest_divergence() -> None:
    """launcher 文件与类型化 argv 不同操作身份时报告摘要冲突。"""

    application_factory = _ApplicationFactory()
    launcher = _Launcher(
        LauncherInvocationV1(
            "knowledge-local-command-launcher",
            KNOWLEDGE_KBCTL_UID_V1,
            PurePosixPath("/run/lyraflock-kb/request.json"),
            _active_request(_OTHER_OPERATION_REF),
            _BASELINE,
            None,
        )
    )
    with pytest.raises(KbctlExecutionError, match="request_digest_conflict"):
        asyncio.run(
            _execute_arguments(
                _active_arguments(),
                application_factory=application_factory,
                launcher=launcher,
            )
        )


def test_operation_status_has_trusted_uid_but_no_request_object() -> None:
    """状态读取仍认证 launcher，但不得形成 AdministrativeCommandRequestV1。"""

    application_factory = _ApplicationFactory()
    control = application_factory.control
    launcher = _Launcher(
        LauncherInvocationV1("knowledge-local-command-launcher", KNOWLEDGE_KBCTL_UID_V1, None, None, _BASELINE, None)
    )
    output = asyncio.run(
        _execute_arguments(
            ("operation", "status", "--operation-ref", _OPERATION_REF),
            application_factory=application_factory,
            launcher=launcher,
        )
    )
    document = json.loads(output)
    assert set(document) == {
        "operation_ref",
        "space_ref",
        "command_type",
        "state",
        "result_digest",
        "failure_code",
        "accepted_at",
        "completed_at",
        "status_detail",
        "observed_at",
    }
    assert document["status_detail"] == {
        "backup_set": {"backup_set_ref": _BACKUP_SET_REF, "state": "creating"},
        "progress": {"phase": "queued", "needs_refresh": True, "next_action": "wait",
            "next_attempt_at": None, "reason_code": None, "evaluation_run_ref": None, "task_types": []},
    }
    assert document["observed_at"] == "2026-08-29T08:01:00.000000Z"
    assert control.read_calls == [_OPERATION_REF]
    assert launcher.calls
    assert application_factory.build_calls == ["control"]


@pytest.mark.parametrize(
    "status_detail",
    (
        {"server_context": {"repository_credentials": "forbidden"}},
        {
            "build_setup_tasks": [
                {
                    "outbox_ref": _OUTBOX_REF,
                    "task_type": "kb-postgres-backup-once",
                    "state": "pending",
                    "retry_pending": False,
                    "reconciliation_required": False,
                    "payload": {"path": "/forbidden"},
                }
            ]
        },
    ),
    ids=("top-level-server-context", "nested-outbox-payload"),
)
def test_operation_status_detail_rejects_non_whitelisted_internal_data(
    status_detail: dict[str, object],
) -> None:
    """状态详情只接受安全进度字段，不能透传内部对象或路径。"""

    with pytest.raises(ValueError, match="status_detail"):
        OperationStatusDetailV1(status_detail)


def test_operation_status_detail_rejects_fields_from_another_command() -> None:
    """即使字段自身安全，也不能挂到未登记该业务关系的命令。"""

    with pytest.raises(ValueError, match="command_type"):
        OperationStatusV1(
            operation_ref=_OPERATION_REF,
            space_ref="018f0a12-3460-7abc-8123-456789abcdef",
            command_type=OperationCommandTypeV1.SPACE_REGISTER,
            state=OperationStateV1.ACCEPTED,
            result_digest=None,
            failure_code=None,
            accepted_at=datetime(2026, 8, 29, 8, tzinfo=UTC),
            completed_at=None,
            status_detail=OperationStatusDetailV1(
                {"backup_set": {"backup_set_ref": _BACKUP_SET_REF, "state": "creating"}}
            ),
            observed_at=datetime(2026, 8, 29, 8, 1, tzinfo=UTC),
        )


@pytest.mark.parametrize("late_count", (0, 1, 2))
def test_operation_status_preserves_late_completion_count(late_count: int) -> None:
    """物理完成不抹去迟完成数量，且迟完成不能多于已成功义务。"""
    row = {"total_count": 1, "succeeded_count": 1, "completed_late_count": late_count,
           "earliest_due_at": "2026-08-29T08:00:00.000000Z", "still_blocking": False}
    if late_count > 1:
        with pytest.raises(ValueError):
            OperationStatusDetailV1({"deletion_obligations": row})
    else:
        detail = OperationStatusDetailV1({"deletion_obligations": row})
        assert detail.to_json_object()["deletion_obligations"] == row


def test_import_operation_status_exposes_only_the_bound_manifest_digest() -> None:
    """内部导入 runner 可读已接受摘要，但仍不能取得原 payload 或任意路径。"""

    status = OperationStatusV1(
        operation_ref=_OPERATION_REF,
        space_ref="018f0a12-3460-7abc-8123-456789abcdef",
        command_type=OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT,
        state=OperationStateV1.RUNNING,
        result_digest=None,
        failure_code=None,
        accepted_at=datetime(2026, 8, 29, 8, tzinfo=UTC),
        completed_at=None,
        status_detail=OperationStatusDetailV1({"import_manifest_digest": _SHA_A}),
        observed_at=datetime(2026, 8, 29, 8, 1, tzinfo=UTC),
    )

    assert status.status_detail.to_json_object() == {"import_manifest_digest": _SHA_A}


def test_operation_status_detail_preserves_bigint_revision_as_decimal_text() -> None:
    """合法 PostgreSQL bigint 修订号不得被 JSON 安全整数边界截断。"""

    detail = OperationStatusDetailV1(
        {
            "knowledge_version": {
                "knowledge_version_ref": _BACKUP_SET_REF,
                "source_snapshot_ref": _SHA_A,
                "build_input_digest": _SHA_B,
                "built_access_revision": "7",
                "state": "building",
                "state_revision": "9223372036854775807",
            }
        }
    )

    assert detail.to_json_object()["knowledge_version"] == {
        "knowledge_version_ref": _BACKUP_SET_REF,
        "source_snapshot_ref": _SHA_A,
        "build_input_digest": _SHA_B,
        "built_access_revision": "7",
        "state": "building",
        "state_revision": "9223372036854775807",
    }


def test_internal_database_migrate_requires_root_launcher_without_using_human_uid() -> None:
    """迁移先验证 root one-shot 绑定，但不把绑定 UID 传给迁移应用。"""

    application_factory = _ApplicationFactory()
    migration = application_factory.migration
    internal = application_factory.internal
    binding = _migration_binding()
    launcher = _Launcher(LauncherInvocationV1("knowledge-local-command-launcher", 0, None, None, _BASELINE, binding))

    output = asyncio.run(
        _execute_arguments(
            ("internal", "database-migrate"),
            application_factory=application_factory,
            launcher=launcher,
        )
    )
    assert '"applied":false' in output
    assert migration.calls == 1
    assert internal.calls == []
    assert len(launcher.calls) == 1
    assert application_factory.build_calls == ["database-migration"]
    assert application_factory.migration_bindings == [binding]


def test_internal_database_migrate_rejects_unselected_baseline_before_factory() -> None:
    """未选版本不能触发迁移应用构造，更不能抵达 Secret、DNS 或数据库适配器。"""

    old_baseline = make_knowledge_contract_baseline(
        _SHA_A,
        _SHA_B,
        document_version=FOREIGN_DOCUMENT_VERSION,
    )
    application_factory = _ApplicationFactory()
    launcher = _Launcher(
        LauncherInvocationV1(
            "knowledge-local-command-launcher",
            0,
            None,
            None,
            old_baseline,
            _migration_binding(old_baseline),
        )
    )

    with pytest.raises(KbctlExecutionError, match="launcher_binding_unavailable"):
        asyncio.run(
            _execute_arguments(
                ("internal", "database-migrate"),
                application_factory=application_factory,
                launcher=launcher,
            )
        )

    assert application_factory.build_calls == []
    assert application_factory.migration_bindings == []
    assert application_factory.migration.calls == 0


def test_internal_due_builds_only_one_shot_control_application() -> None:
    """实际到期任务只构造 broker/outbox 调度应用，不构造迁移或行政应用。"""

    application_factory = _ApplicationFactory()
    launcher = _Launcher(
        LauncherInvocationV1(
            "knowledge-local-command-launcher", KNOWLEDGE_MAINTENANCE_UID_V1, None, None, _BASELINE, None
        )
    )

    output = asyncio.run(
        _execute_arguments(
            (
                "internal",
                "run-due",
                "--task-set",
                "qdrant-control",
                "--reconcile-result-unknown",
            ),
            application_factory=application_factory,
            launcher=launcher,
        )
    )

    assert '"command":"run-due"' in output
    assert application_factory.internal.calls == [
        (InternalScheduledInvocationV1(
            InternalControlCommandV1.RUN_DUE, task_set=InternalDueTaskSetV1.QDRANT_CONTROL,
        ), KNOWLEDGE_MAINTENANCE_UID_V1)
    ]
    assert application_factory.build_calls == ["internal-control"]


def test_removed_baseline_command_is_rejected_before_launcher() -> None:
    """没有执行实现的旧命令不再进入安装身份核验或控制服务。"""
    application_factory = _ApplicationFactory()
    launcher = _Launcher(LauncherInvocationV1(
        "knowledge-local-command-launcher", 0, None, None, _BASELINE, None,
    ))
    with pytest.raises(KnowledgeContractError, match="固定命令集"):
        asyncio.run(_execute_arguments(
            ("internal", "access-change-baseline-publish"),
            application_factory=application_factory, launcher=launcher,
        ))
    assert application_factory.build_calls == []


@pytest.mark.parametrize("exception_type", [RuntimeError, ValueError])
def test_unexpected_control_failure_reports_safe_location(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], exception_type: type[Exception],
) -> None:
    """未知适配器错误保留可定位位置，正文和局部变量不进入 CLI 或页面诊断。"""
    from agent_contracts.observability.failure_location import is_failure_location_record_v1

    async def fail(*args: object, **kwargs: object) -> str:
        raise exception_type("private document body and credential must not reach diagnostics")

    monkeypatch.setattr(composition, "run_kbctl_v1", fail)
    assert main(("--help",)) == 70
    captured = capsys.readouterr()
    records = [json.loads(line) for line in captured.err.splitlines()]
    assert records[0] == {"failure_code": "control_operation_failed"}
    assert is_failure_location_record_v1(records[1])
    assert records[1]["causes"][0]["function"] == "fail"
    assert "private document" not in captured.err and captured.out == ""


def test_database_statement_failure_is_not_reported_as_network_fault(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """数据库语句错误经组合根归一化后保留 SQLSTATE，CLI 不依赖具体驱动异常。"""
    import psycopg

    from agent_contracts.observability.failure_location import is_failure_location_record_v1
    from knowledge_base.adapters.postgres.connection import _raise_sanitized_postgres_error

    async def fail(*args: object, **kwargs: object) -> Never:
        del args, kwargs
        _raise_sanitized_postgres_error(psycopg.errors.AmbiguousFunction("private body and credential"))

    monkeypatch.setattr(composition, "execute_kbctl_invocation_v1", fail)
    monkeypatch.setattr(composition, "build_kbctl_application_factory_v1", lambda: object())
    assert main(_active_arguments()) == 70
    captured = capsys.readouterr()
    records = [json.loads(line) for line in captured.err.splitlines()]
    assert records[0] == {"failure_code": "postgres_statement_failed"}
    assert is_failure_location_record_v1(records[1])
    assert records[1]["causes"][0]["sqlstate"] == "42725"
    assert "private" not in captured.err and "postgres_connection_unavailable" not in captured.err

@pytest.mark.parametrize(
    ("error", "failure_code", "exit_code"),
    (
        (pytest.param("credential", "postgres_credentials_unavailable", 78, id="credential")),
        (pytest.param("connection", "postgres_connection_unavailable", 69, id="connection")),
        (pytest.param("rejected", "space_not_writable", 65, id="statement-rejected")),
    ),
)
def test_postgres_failures_are_normalized_before_cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: str,
    failure_code: str,
    exit_code: int,
) -> None:
    """CLI 只消费统一 kbctl 失败合同，不直接识别 PostgreSQL adapter 异常。"""
    from knowledge_base.adapters.postgres.contract import (
        PostgresConnectionError,
        PostgresCredentialError,
        PostgresStatementRejectedError,
    )

    failures = {
        "credential": PostgresCredentialError(),
        "connection": PostgresConnectionError(),
        "rejected": PostgresStatementRejectedError("space_not_writable"),
    }

    async def fail(*args: object, **kwargs: object) -> Never:
        del args, kwargs
        raise failures[error]

    monkeypatch.setattr(composition, "execute_kbctl_invocation_v1", fail)
    monkeypatch.setattr(composition, "build_kbctl_application_factory_v1", lambda: object())

    assert main(_active_arguments()) == exit_code
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == json.dumps(
        {"failure_code": failure_code},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ) + "\n"


def test_invalid_arguments_are_sanitized_without_echoing_values(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """误传的 Secret 或路径只形成固定错误 JSON，不进入 stderr。"""

    secret_value = "must-not-appear-in-stderr"
    exit_code = main(("internal", "database-migrate", "--password", secret_value))

    captured = capsys.readouterr()
    assert exit_code == 65
    assert captured.out == ""
    assert captured.err == '{"failure_code":"control_contract_invalid"}\n'
    assert secret_value not in captured.err


def test_production_main_rejects_unimplemented_backup_route_before_launcher(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """未实现的备份路由在解析层关闭，不尝试 launcher 或 PostgreSQL。"""

    exit_code = main(("backup.create.v1", "--operation-ref", _OPERATION_REF))

    captured = capsys.readouterr()
    assert exit_code == 65
    assert captured.out == ""
    assert captured.err == '{"failure_code":"control_contract_invalid"}\n'


def test_production_control_runtime_wires_existing_adapters_without_static_success(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """生产组合使用真实仓储/调度/runtime，并在领取前拒绝未登记 profile。"""

    context, baseline = _production_identity()
    runtime = build_production_control_runtime_v1(
        launcher_context=context,
        version_baseline=baseline,
        service_endpoints=_SERVICE_ENDPOINTS,
    )

    assert isinstance(runtime, ProductionControlRuntimeV1)
    assert isinstance(runtime.outbox_repository, PostgresOutboxTaskRepository)
    assert isinstance(runtime.one_shot_runtime, PosixOneShotTaskRuntimeV1)
    assert isinstance(runtime.scheduler, InternalControlScheduler)
    assert runtime.scheduler._repository is runtime.outbox_repository
    assert runtime.scheduler._runtime is runtime.one_shot_runtime
    # 消费者必须使用宿主实际挂载的私有 tmpfs；镜像的只读 /run 不提供暂存目录。
    assert runtime.one_shot_runtime._input_root == Path(DockerTmpfsTargetV1.TEMPORARY.value)

    claim_calls: list[OutboxTaskTypeV1] = []

    async def record_forbidden_claim(
        task_type: OutboxTaskTypeV1,
        *,
        action: object,
    ) -> None:
        del action
        claim_calls.append(task_type)

    monkeypatch.setattr(runtime.outbox_repository, "claim_next", record_forbidden_claim)
    with pytest.raises(RuntimeError, match="internal_command_not_schedulable"):
        asyncio.run(
            runtime.scheduler.run_fixed_due_command(
                InternalScheduledInvocationV1(InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE),
                caller_uid=KNOWLEDGE_MAINTENANCE_UID_V1,
            )
        )
    assert claim_calls == []
    # 缺失暂存根必须在申请 broker ticket 和数据库领取之前拒绝。
    runtime.one_shot_runtime._input_root = tmp_path / "missing-task-input-root"

    def reject_broker_exchange(*_args: object, **_kwargs: object) -> Never:
        """若缺件后仍访问 broker，立即暴露领取前顺序错误。"""
        raise AssertionError("missing input root reached broker")

    monkeypatch.setattr(runtime.one_shot_runtime._transport, "exchange", reject_broker_exchange)
    with pytest.raises(LocalLauncherFailure, match="broker_task_input_unavailable"):
        asyncio.run(
            runtime.one_shot_runtime.require_profile(OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH, reconcile_only=False)
        )


def test_production_factory_keeps_admin_and_migration_free_of_internal_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """行政与迁移分支只装配各自 adapter，不读取 runtime 身份或构造 scheduler。"""

    def forbid_internal_identity() -> tuple[LauncherContextV1, KnowledgeContractBaselineV1]:
        raise AssertionError("非 internal due 路由不得读取 broker runtime 身份")

    from knowledge_base.adapters.postgres import database_migration as database_migration_module
    from knowledge_base.adapters.postgres import migrations as migrations_module

    expected_migration = migrations_module.MigrationIdentity(
        "v0.0.3",
        "baseline.sql",
        "e" * 64,
    )
    locked_catalog_digest = b"s" * 32
    monkeypatch.setattr(composition, "_load_control_runtime_identity_v1", forbid_internal_identity)
    monkeypatch.setattr(composition, "_load_control_service_endpoints_v1", lambda *_args: _SERVICE_ENDPOINTS)
    monkeypatch.setattr(migrations_module, "locked_migration_identity", lambda: expected_migration)
    monkeypatch.setattr(migrations_module, "locked_catalog_identity_digest", lambda: locked_catalog_digest)
    monkeypatch.setattr(database_migration_module, "locked_migration_identity", lambda: expected_migration)
    monkeypatch.setattr(
        database_migration_module,
        "locked_catalog_identity_digest",
        lambda: locked_catalog_digest,
    )
    binding = DatabaseMigrationBindingV1(
        version_baseline=_BASELINE,
        migration_artifact_version="v0.0.3",
        migration_filename="baseline.sql",
        ddl_sha256="sha256:" + "e" * 64,
        locked_catalog_identity_digest=locked_catalog_digest,
        launcher_binding_record_digest=_SHA_A,
        project_image_verification_record_digest=_SHA_B,
        project_image_manifest_digest="sha256:" + "9" * 64,
    )
    migrated_bindings: list[DatabaseMigrationBindingV1] = []

    async def migrate_database(
        _self: object,
        selected_binding: DatabaseMigrationBindingV1,
    ) -> DatabaseMigrationResultV1:
        migrated_bindings.append(selected_binding)
        return DatabaseMigrationResultV1(
            binding=selected_binding,
            applied=False,
            catalog_identity_digest=locked_catalog_digest,
                   description_digest=b"d" * 32,
                   description_changed_count=3,
        )

    monkeypatch.setattr(
        database_migration_module.PostgresDatabaseMigrationAdapter,
        "migrate_database",
        migrate_database,
    )

    factory = build_kbctl_application_factory_v1()
    control = factory.build_control()
    migration = factory.build_database_migration(binding)
    migration_result = asyncio.run(migration.migrate())

    assert isinstance(factory, ProductionKbctlApplicationFactoryV1)
    assert isinstance(control, KnowledgeControlService)
    assert isinstance(control._repository, PostgresControlOperationRepository)
    assert isinstance(migration, KnowledgeDatabaseMigrationService)
    assert migration_result.binding is binding
    assert migration_result.catalog_identity_digest == locked_catalog_digest
    assert migrated_bindings == [binding]


def test_production_factory_builds_internal_runtime_only_on_internal_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """internal due 分支才绑定 launcher invocation、outbox、result consumer 与 scheduler。"""

    identity = _production_identity()
    monkeypatch.setattr(composition, "_load_control_runtime_identity_v1", lambda: identity)
    monkeypatch.setattr(composition, "_load_control_service_endpoints_v1", lambda *_args: _SERVICE_ENDPOINTS)

    factory = build_kbctl_application_factory_v1()
    internal = factory.build_internal_control()

    assert isinstance(internal, KnowledgeInternalControlService)
    assert isinstance(internal._scheduler, InternalControlScheduler)
    assert isinstance(internal._scheduler._repository, PostgresOutboxTaskRepository)
    assert isinstance(internal._scheduler._runtime, PosixOneShotTaskRuntimeV1)


@pytest.mark.parametrize("digest_field", ("candidate_lock_digest", "version_manifest_digest"))
def test_production_runtime_rejects_launcher_and_baseline_digest_mismatch(
    digest_field: str,
) -> None:
    """runtime 不能把另一知识合同基线绑定到当前 launcher invocation。"""

    context, baseline = _production_identity()
    mismatched_values = baseline.to_json_object()
    mismatched_values[digest_field] = "sha256:" + "c" * 64
    mismatched_baseline = KnowledgeContractBaselineV1(**mismatched_values)

    with pytest.raises(LocalLauncherFailure, match="launcher_binding_unavailable"):
        build_production_control_runtime_v1(
            launcher_context=context,
            version_baseline=mismatched_baseline,
        )


def test_production_runtime_rejects_baseline_different_from_release_truth(
    real_release_selection: None,
) -> None:
    """真实发布选择之外的另一合法知识合同基线不得进入 adapter。"""

    del real_release_selection
    selected_version = version_contract.selected_knowledge_base_contract_version_v1()
    current_baseline = KnowledgeContractBaselineV1(selected_version, _SHA_A, _SHA_B)
    context, current_baseline = _production_identity(current_baseline)
    current_runtime = build_production_control_runtime_v1(
        launcher_context=context,
        version_baseline=current_baseline,
        service_endpoints=_SERVICE_ENDPOINTS,
    )
    assert isinstance(current_runtime, ProductionControlRuntimeV1)

    different_version = FOREIGN_DOCUMENT_VERSION
    other_baseline = KnowledgeContractBaselineV1(
        document_version=different_version,
        candidate_lock_digest=current_baseline.candidate_lock_digest,
        version_manifest_digest=current_baseline.version_manifest_digest,
    )

    with pytest.raises(LocalLauncherFailure, match="launcher_binding_unavailable"):
        build_production_control_runtime_v1(
            launcher_context=context,
            version_baseline=other_baseline,
        )


@pytest.mark.parametrize("outcomes,expected,hint", (
    (((), ()), (), AccessPublicationHintV1.NONE),
    (((OutboxTaskTypeV1.QDRANT_CONTROL,), ()), (OutboxTaskTypeV1.QDRANT_CONTROL,), AccessPublicationHintV1.NONE),
    (((OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH,), (OutboxTaskTypeV1.DELETION,)),
     (OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH, OutboxTaskTypeV1.DELETION), AccessPublicationHintV1.REQUIRED),
    (((OutboxTaskTypeV1.QDRANT_CONTROL,), None), (OutboxTaskTypeV1.QDRANT_CONTROL,),
     AccessPublicationHintV1.UNAVAILABLE),
    ((None, None), (), AccessPublicationHintV1.UNAVAILABLE),
))
def test_followup_observation_collects_original_operation_facts_without_guessing(
    outcomes: tuple[tuple[OutboxTaskTypeV1, ...] | None, ...], expected: tuple[OutboxTaskTypeV1, ...],
    hint: AccessPublicationHintV1, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同轮访问阳性不会漏掉后续操作；读取失败保留已经证实的类型并明确无法证明阴性。"""
    factory = _ApplicationFactory()
    calls: list[str] = []
    refs = (_OPERATION_REF, _OTHER_OPERATION_REF)

    async def read(reference: str) -> OperationFollowUpV1:
        calls.append(reference)
        outcome = outcomes[refs.index(reference)]
        if outcome is None:
            raise OSError("synthetic observation unavailable")
        return OperationFollowUpV1(reference, outcome, True)

    monkeypatch.setattr(factory.control, "read_follow_up", read)
    result = asyncio.run(runtime._observe_follow_up_v1(
        (_OTHER_OPERATION_REF, _OPERATION_REF, _OPERATION_REF), application_factory=factory,
        control=None, remaining_seconds=900,
    ))
    builds = tuple(ref for ref, outcome in zip(refs, outcomes, strict=True) if outcome is not None)
    assert result == (expected, hint, builds)
    assert calls == list(refs) and factory.build_calls == ["control"]


def test_followup_uses_one_remaining_budget_and_propagates_external_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单个慢读取耗尽本轮窗口后取消连接等待，不为每项重新给五秒；外部取消继续传播。"""
    factory = _ApplicationFactory()
    calls: list[str] = []
    cancelled: list[bool] = []

    async def slow_read(reference: str) -> OperationFollowUpV1:
        calls.append(reference)
        try:
            await asyncio.sleep(1)
        finally:
            cancelled.append(True)
        return OperationFollowUpV1(reference, (), False)

    monkeypatch.setattr(factory.control, "read_follow_up", slow_read)
    result = asyncio.run(runtime._observe_follow_up_v1(
        (_OPERATION_REF, _OTHER_OPERATION_REF), application_factory=factory,
        control=None, remaining_seconds=0.02,
    ))
    assert result == ((), AccessPublicationHintV1.UNAVAILABLE, ())
    assert calls == [_OPERATION_REF] and cancelled == [True]

    async def externally_cancelled(_reference: str) -> OperationFollowUpV1:
        raise asyncio.CancelledError

    monkeypatch.setattr(factory.control, "read_follow_up", externally_cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runtime._observe_follow_up_v1(
            (_OPERATION_REF,), application_factory=factory, control=None, remaining_seconds=900,
        ))


@pytest.mark.parametrize("command", (InternalControlCommandV1.RUN_DUE,
                                     InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE))
def test_private_execution_preserves_public_summary_and_excludes_publication_self_observation(
    command: InternalControlCommandV1, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """零计数也可携带本轮原操作；私有观察失败不改公开摘要，发布自身不构造额外 reader。"""
    factory = _ApplicationFactory()
    internal = InternalControlTaskResultV1(command, 0, _DIGEST, related_operation_refs=(_OPERATION_REF,))

    async def run(_invocation: object, **_kwargs: object) -> InternalControlTaskResultV1:
        return internal

    async def unavailable(_reference: str) -> OperationFollowUpV1:
        raise OSError("synthetic observation unavailable")

    monkeypatch.setattr(factory.internal, "run", run)
    monkeypatch.setattr(factory.control, "read_follow_up", unavailable)
    invocation = InternalScheduledInvocationV1(command, InternalDueTaskSetV1.QDRANT_CONTROL
                                              if command is InternalControlCommandV1.RUN_DUE else None)
    launcher = _Launcher(LauncherInvocationV1(
        "knowledge-local-command-launcher", KNOWLEDGE_MAINTENANCE_UID_V1
        if command is InternalControlCommandV1.RUN_DUE else 0, None, None, _BASELINE, None,
        _OPERATION_REF, _SHA_A, 900.0,
    ))
    output = asyncio.run(execute_kbctl_invocation_v1(
        invocation, application_factory=factory, launcher=launcher, execution_envelope=True,
    ))
    decoded = KbctlExecutionEnvelopeV1.decode(output.encode(), invocation_ref=_OPERATION_REF, invocation_digest=_SHA_A)
    assert decoded.public_stdout == runtime._render_internal_task_result(internal)
    assert "related_operation_refs" not in decoded.public_stdout
    assert decoded.access_publication is (AccessPublicationHintV1.UNAVAILABLE
        if command is InternalControlCommandV1.RUN_DUE else AccessPublicationHintV1.NONE)
    assert factory.build_calls == [
        "internal-control", *(["control"] if command is InternalControlCommandV1.RUN_DUE else []),
    ]
