"""验证 kbctl 只把固定逐字段参数转换为冻结控制 DTO。"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.application.control.kbctl_runtime import parse_kbctl_invocation_v1
from knowledge_base.domain.governance.control import (
    AdministrativeCommandInvocationV1,
    AdministrativeCommandRequestV1,
    DatabaseMigrationInvocationV1,
    ImportPackageProcessingInvocationV1,
    InternalScheduledInvocationV1,
    KnowledgeVersionBuildProcessingInvocationV1,
    OperationStatusInvocationV1,
    parse_canonical_administrative_request_v1,
)

_OPERATION_REF = "018f0a12-3456-7abc-8123-456789abcdef"
_SPACE_REF = "018f0a12-3457-7abc-8123-456789abcdef"
_OBJECT_REF = "018f0a12-3458-7abc-8123-456789abcdef"
_SECOND_OBJECT_REF = "018f0a12-3459-7abc-8123-456789abcdef"
_DIGEST = "sha256:" + "ab" * 32
_SCOPED_ARGUMENTS = (
    "--space-ref",
    _SPACE_REF,
    "--expected-access-revision",
    "7",
)

_COMMAND_ARGUMENTS: Mapping[str, tuple[str, ...]] = {
    "space.register.v1": (
        "--audience-kind",
        "organization_private",
        "--organization-context-ref",
        "organization-1",
        "--use-context",
        "general_assistance",
    ),
    "space.close.v1": _SCOPED_ARGUMENTS,
    "import_package.accept.v1": (*_SCOPED_ARGUMENTS, "--manifest-digest", _DIGEST),
    "source.revoke.v1": (*_SCOPED_ARGUMENTS, "--source-ref", _OBJECT_REF),
    "material_access.assign.v1": (
        *_SCOPED_ARGUMENTS,
        "--material-ref",
        _OBJECT_REF,
        "--acl-policy-ref",
        _SECOND_OBJECT_REF,
        "--acl-policy-version",
        "11",
    ),
    "knowledge_version.build.v1": (
        *_SCOPED_ARGUMENTS, "--build-scope", "document", "--review-source", _OBJECT_REF + ":none",
    ),
    "knowledge_version.activate.v1": (
        *_SCOPED_ARGUMENTS,
        "--knowledge-version-ref",
        _OBJECT_REF,
        "--expected-version-revision",
        "13",
    ),
    "knowledge_version.deactivate.v1": (
        *_SCOPED_ARGUMENTS,
        "--knowledge-version-ref",
        _OBJECT_REF,
        "--expected-version-revision",
        "13",
    ),
    "knowledge_version.delete.v1": (
        *_SCOPED_ARGUMENTS,
        "--knowledge-version-ref",
        _OBJECT_REF,
        "--expected-version-revision",
        "13",
    ),
    "build_attempt.cancel.v1": (*_SCOPED_ARGUMENTS, "--attempt-ref", _OBJECT_REF),
}


def _external_arguments(command: str, extra: Sequence[str] = ()) -> tuple[str, ...]:
    """构造一条合法外部命令，再由调用方附加单个负向变异。"""

    return (
        command,
        "--operation-ref",
        _OPERATION_REF,
        *_COMMAND_ARGUMENTS[command],
        *extra,
    )


def _administrative_request(arguments: Sequence[str]) -> AdministrativeCommandRequestV1:
    """经唯一公开 parser 取出外部命令的类型化请求。"""

    invocation = parse_kbctl_invocation_v1(arguments)
    assert isinstance(invocation, AdministrativeCommandInvocationV1)
    return invocation.request


@pytest.mark.parametrize("command", sorted(_COMMAND_ARGUMENTS))
def test_external_commands_are_typed_documents_of_machine_truth(
    command: str,
) -> None:
    """每个当前具备应用链的命令只产生六字段请求。"""

    request = _administrative_request(_external_arguments(command))
    canonical = json.loads(request.canonical_bytes)

    assert request.command_type.value == command
    assert set(canonical) == {
        "schema_version",
        "operation_ref",
        "command_type",
        "space_ref",
        "expected_access_revision",
        "payload",
    }
    assert len(request.request_digest) == 32


def test_canonical_request_has_one_golden_idempotency_identity() -> None:
    """固定键序、uint64 字符串编码与摘要，避免 CLI/数据库各自规范化。"""

    request = _administrative_request(
        (
            "space.close.v1",
            "--operation-ref",
            _OPERATION_REF,
            "--space-ref",
            _SPACE_REF,
            "--expected-access-revision",
            "18446744073709551615",
        )
    )

    assert request.canonical_bytes == (
        b'{"command_type":"space.close.v1",'
        b'"expected_access_revision":"18446744073709551615",'
        b'"operation_ref":"018f0a12-3456-7abc-8123-456789abcdef",'
        b'"payload":{},"schema_version":1,'
        b'"space_ref":"018f0a12-3457-7abc-8123-456789abcdef"}'
    )
    assert request.request_digest == bytes.fromhex("f93fa55c2eeba1765d9b398f222763188f49dcb0a6be985e522469c4e83414e3")


def test_canonical_json_primitive_preserves_utf16_key_order() -> None:
    """共享原语继续按 UTF-16 code unit 排序，而不是 Python code point 顺序。"""

    assert canonical_json_bytes_v1({"\ue000": "bmp", "😀": "pair"}) == '{"😀":"pair","\ue000":"bmp"}'.encode()


@pytest.mark.parametrize(
    ("value", "failure"),
    (
        ({"value": 1 << 53}, "规范 JSON 数字超出安全整数范围"),
        ({"value": "\ud800"}, "canonical JSON string 不得包含孤立代理项"),
        ({"value": 1.5}, "规范请求包含冻结值域以外的类型"),
    ),
)
def test_canonical_json_primitive_preserves_closed_value_errors(
    value: dict[str, object],
    failure: str,
) -> None:
    """数值、Unicode 与类型越界继续返回同一合同错误和机器可诊断文本。"""

    with pytest.raises(KnowledgeContractError, match=failure):
        canonical_json_bytes_v1(value)


def test_launcher_file_parser_accepts_only_exact_canonical_bytes() -> None:
    """固定请求文件可恢复同一 DTO，但等价的非规范 JSON 必须失败。"""

    request = _administrative_request(_external_arguments("space.close.v1"))

    parsed = parse_canonical_administrative_request_v1(request.canonical_bytes)

    assert parsed == request
    with pytest.raises(KnowledgeContractError, match="规范字节"):
        parse_canonical_administrative_request_v1(b" " + request.canonical_bytes)


def test_import_retry_predecessor_is_part_of_the_submission_identity() -> None:
    """指定失败尝试后，重传身份不能悄悄移到同一资料包的另一轮。"""
    original = _administrative_request(_external_arguments("import_package.accept.v1"))
    document = json.loads(original.canonical_bytes)
    document["payload"]["retry_previous_operation_ref"] = _OBJECT_REF
    retry = parse_canonical_administrative_request_v1(canonical_json_bytes_v1(document))
    assert retry.payload.to_canonical_object()["retry_previous_operation_ref"] == _OBJECT_REF
    assert retry.request_digest != original.request_digest
    document["payload"]["retry_previous_operation_ref"] = _SECOND_OBJECT_REF
    other = parse_canonical_administrative_request_v1(canonical_json_bytes_v1(document))
    assert other.request_digest != retry.request_digest
    document["payload"]["retry_previous_operation_ref"] = None
    with pytest.raises(KnowledgeContractError, match="retry_previous_operation_ref"):
        parse_canonical_administrative_request_v1(canonical_json_bytes_v1(document))


def test_launcher_file_parser_rejects_extra_and_duplicate_machine_fields() -> None:
    """launcher 请求文件不得借重复键或新增字段扩大六字段公开合同。"""

    request = _administrative_request(_external_arguments("space.close.v1"))
    document = json.loads(request.canonical_bytes)
    document["internal_context"] = {}
    with pytest.raises(KnowledgeContractError, match="字段集合"):
        parse_canonical_administrative_request_v1(json.dumps(document, separators=(",", ":"), sort_keys=True).encode())
    duplicated = request.canonical_bytes.replace(
        b'"schema_version":1',
        b'"schema_version":1,"schema_version":1',
    )
    with pytest.raises(KnowledgeContractError, match="重复字段"):
        parse_canonical_administrative_request_v1(duplicated)


@pytest.mark.parametrize(
    ("arguments", "invocation_type"),
    (
        (
            ("operation", "status", "--operation-ref", _OPERATION_REF),
            OperationStatusInvocationV1,
        ),
        (("internal", "database-migrate"), DatabaseMigrationInvocationV1),
        (("internal", "access-change-publish-due"), InternalScheduledInvocationV1),
        (
            ("internal", "process-import-package", "--operation-ref", _OPERATION_REF),
            ImportPackageProcessingInvocationV1,
        ),
        (
            ("internal", "process-knowledge-version-build", "--operation-ref", _OPERATION_REF),
            KnowledgeVersionBuildProcessingInvocationV1,
        ),
        (
            (
                "internal",
                "run-due",
                "--task-set",
                "qdrant-control",
                "--reconcile-result-unknown",
            ),
            InternalScheduledInvocationV1,
        ),
    ),
    ids=(
        "operation-status",
        "database-migrate",
        "access-change-publish-due",
        "process-import-package",
        "process-knowledge-version-build",
        "run-due",
    ),
)
def test_non_administrative_routes_are_closed_typed_invocations(
    arguments: tuple[str, ...],
    invocation_type: type[object],
) -> None:
    """只读与内部入口只能形成固定公开调用对象。"""

    invocation = parse_kbctl_invocation_v1(arguments)

    assert isinstance(invocation, invocation_type)
    assert not isinstance(invocation, AdministrativeCommandInvocationV1)


@pytest.mark.parametrize(
    "forbidden_arguments",
    (
        ("--payload-json", "{}"),
        ("--payload", "{}"),
        ("--request-file", "/tmp/request.json"),
        ("--path", "/tmp/request.json"),
        ("--volume", "/tmp:/request"),
        ("--env-file", "/tmp/kbctl.env"),
        ("--docker-socket", "/var/run/docker.sock"),
        ("--network", "host"),
    ),
    ids=(
        "generic-json",
        "generic-payload",
        "request-file",
        "generic-path",
        "container-volume",
        "container-env",
        "container-engine",
        "container-network",
    ),
)
def test_external_command_rejects_generic_path_and_container_passthrough(
    forbidden_arguments: tuple[str, str],
) -> None:
    """合法命令后附加任一通用透传面都必须由严格 parser 拒绝。"""

    with pytest.raises(KnowledgeContractError):
        parse_kbctl_invocation_v1(_external_arguments("space.close.v1", forbidden_arguments))


@pytest.mark.parametrize(
    "forged_payload",
    (
        {"source_snapshot_ref": "forged-reference"},
        {"caller_note": "not-accepted"},
    ),
    ids=("source-inventory-reference", "arbitrary-field"),
)
def test_build_command_caller_cannot_submit_or_forge_payload_fields(
    forged_payload: dict[str, object],
) -> None:
    """来源清单仍由数据库生成；调用方只提交摘要绑定的显式治理评审。"""

    valid_request = _administrative_request(_external_arguments("knowledge_version.build.v1"))
    canonical = json.loads(valid_request.canonical_bytes)

    assert canonical["payload"] == {
        "build_scope": "document",
        "source_governance_review": [{"source_version_ref": _OBJECT_REF, "conflict_group_ref": None}],
    }
    with pytest.raises(KnowledgeContractError):
        _administrative_request(
            (*_external_arguments("knowledge_version.build.v1"), "--source-snapshot-ref", "forged-reference")
        )

    canonical["payload"] = forged_payload
    with pytest.raises(KnowledgeContractError, match="payload 字段集合"):
        parse_canonical_administrative_request_v1(canonical_json_bytes_v1(canonical))


def test_build_command_can_complete_without_evaluation_binding() -> None:
    """正式构建的请求中没有评测字段；额外评测字段不能绕过闭集。"""
    canonical = json.loads(_administrative_request(
        _external_arguments("knowledge_version.build.v1")
    ).canonical_bytes)
    request = parse_canonical_administrative_request_v1(canonical_json_bytes_v1(canonical))
    assert set(request.payload.to_canonical_object()) == {"build_scope", "source_governance_review"}
    canonical["payload"]["evaluation_dataset_ref"] = _SECOND_OBJECT_REF
    with pytest.raises(KnowledgeContractError, match="payload 字段集合"):
        parse_canonical_administrative_request_v1(canonical_json_bytes_v1(canonical))


def test_build_command_rejects_old_evaluation_options() -> None:
    """公开构建命令无法重新建立评测前置条件。"""
    with pytest.raises(KnowledgeContractError):
        parse_kbctl_invocation_v1((*_external_arguments("knowledge_version.build.v1"),
                                   "--evaluation-dataset-ref", _SECOND_OBJECT_REF))


@pytest.mark.parametrize("review", (
    [], [{"source_version_ref": _OBJECT_REF}],
    [{"source_version_ref": _SECOND_OBJECT_REF, "conflict_group_ref": None},
     {"source_version_ref": _OBJECT_REF, "conflict_group_ref": None}],
))
def test_build_governance_requires_ordered_explicit_sources(review: list[dict[str, object]]) -> None:
    """缺来源、缺显式冲突值或乱序输入不能形成新构建。"""
    valid = _administrative_request(_external_arguments("knowledge_version.build.v1"))
    document = json.loads(valid.canonical_bytes)
    document["payload"]["source_governance_review"] = review
    with pytest.raises(KnowledgeContractError):
        parse_canonical_administrative_request_v1(canonical_json_bytes_v1(document))


@pytest.mark.parametrize(
    "arguments",
    (
        ("execute", "--payload-json", "{}"),
        ("operation", "status", "--operation-ref", _OPERATION_REF, "--request-file", "/tmp/request.json"),
        ("internal", "run-due", "--task-set", "rights-expiry"),
        ("backup.create.v1", "--operation-ref", _OPERATION_REF),
        ("backup.verify.v1", "--operation-ref", _OPERATION_REF, "--backup-set-ref", _OBJECT_REF),
        ("restore.verify.v1", "--operation-ref", _OPERATION_REF, "--backup-set-ref", _OBJECT_REF),
        ("restore.initialize.v1", "--operation-ref", _OPERATION_REF, "--recovery-check-ref", _OBJECT_REF),
        ("internal", "access-change-publish-due", "--task-set", "qdrant-control"),
        ("internal", "backup-due"),
        ("internal", "backup-retention-due"),
        ("internal", "backup-verify-due"),
        ("internal", "database-migrate", "--connection-file", "/tmp/postgres.conf"),
        ("internal", "process-import-package"),
        ("internal", "process-import-package", "--operation-ref", _OPERATION_REF, "--path", "/tmp/package"),
        ("internal", "process-import-package", "--operation-ref", "not-a-uuidv7"),
    ),
    ids=(
        "generic-command",
        "status-extra-field",
        "mutable-task-set",
        "backup-create-unavailable",
        "backup-verify-unavailable",
        "restore-verify-unavailable",
        "restore-initialize-unavailable",
        "access-publish-task-set-forbidden",
        "backup-due-unavailable",
        "backup-retention-unavailable",
        "backup-verify-due-unavailable",
        "migration-credential-path",
        "import-operation-ref-required",
        "import-path-forbidden",
        "import-operation-ref-invalid",
    ),
)
def test_unknown_or_widened_route_is_rejected(arguments: tuple[str, ...]) -> None:
    """未知命令、额外状态字段、现场任务集和凭据路径均不能形成调用。"""

    with pytest.raises(KnowledgeContractError):
        parse_kbctl_invocation_v1(arguments)


def test_model_evaluation_requires_application_admission() -> None:
    """底层 CLI 不伪造应用账户与实例模型快照。"""
    with pytest.raises(KnowledgeContractError):
        parse_kbctl_invocation_v1(("knowledge_version.evaluate.v1", "--operation-ref", _OPERATION_REF))
