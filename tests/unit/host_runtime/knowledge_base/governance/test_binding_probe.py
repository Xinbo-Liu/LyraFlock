"""验证固定 binding provider 的输入字段、结果/验证记录同源和安装制品身份。"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import zipfile
from contextlib import nullcontext
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from agent_contracts.deployment.runtime_layout import HOST_PYTHON312_EXECUTABLE_PATH
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.observability.failure_location import failure_location_record_v1
from deploy.knowledge_base import binding_probe_artifact as probe_artifact_builder
from deploy.knowledge_base.binding_probe_artifact import (
    BINDING_PROBE_TARGET,
    BindingProbeInstallArtifactV1,
    build_binding_probe_install_artifact_v1,
)
from deploy.knowledge_base.kbctl_launch_artifact import KbctlLaunchInstallArtifactV1
from knowledge_base.adapters.execution import linux_launcher_proofs
from knowledge_base.adapters.execution.linux_launcher_proofs import (
    _artifact_image_digest_input_v1 as _launcher_artifact_image_digest_input_v1,
)
from knowledge_base.adapters.execution.linux_launcher_proofs import (
    _canonical_digest_v1 as _launcher_canonical_digest_v1,
)
from knowledge_base.adapters.execution.linux_launcher_proofs import (
    _launcher_digest_input_v1 as _launcher_digest_input_v1,
)
from knowledge_base.adapters.governance.binding_probe import (
    _artifact_image_digest_input_v1 as _probe_artifact_image_digest_input_v1,
)
from knowledge_base.adapters.governance.binding_probe import _BindingProbeApplicationV1, _parse_request_v1
from knowledge_base.adapters.governance.binding_probe import (
    _canonical_digest_v1 as _probe_canonical_digest_v1,
)
from knowledge_base.adapters.governance.binding_probe import (
    _launcher_digest_input_v1 as _probe_launcher_digest_input_v1,
)
from knowledge_base.adapters.governance.binding_probe_contract import BindingProbeFailure
from knowledge_base.domain.governance.binding_identity import (
    BindingEvidenceMismatch,
    resolve_binding_object_ref_v1,
)
from scripts.common.candidate_wheel import CandidateWheel
from tests.unit.host_runtime.knowledge_base.governance._binding_probe_test_support import (
    _SHA_A,
    _SHA_B,
    _SOURCE_COMMIT,
    ROOT,
    _candidate_bytes,
    _Host,
    _request,
)

_CALLER_EVIDENCE_REQUEST = (
    b'{"frozen_input_digest":"'
    + _SHA_A.encode()
    + b'","procedure_id":"bind:knowledge-local-command-launcher:v1","evidence":{}}'
)
_NONCANONICAL_REQUEST = (
    b'{"procedure_id":"bind:knowledge-local-command-launcher:v1","frozen_input_digest":"' + _SHA_A.encode() + b'"}\n'
)
_DUPLICATE_PROCEDURE_REQUEST = (
    b'{"procedure_id":"bind:knowledge-local-command-launcher:v1",'
    b'"procedure_id":"bind:knowledge-local-command-launcher:v1","frozen_input_digest":"' + _SHA_A.encode() + b'"}'
)


@pytest.mark.skipif(os.name != "posix", reason="运行绑定使用 Linux systemd 与身份模块")
@pytest.mark.parametrize(
    ("directives", "accepted"),
    (
        ("OnActiveSec=1s\nOnUnitInactiveSec=60s\n", True),
        ("OnCalendar=*-*-* *:*:00 UTC\nPersistent=true\n", False),
        ("OnActiveSec=1s\nOnUnitInactiveSec=60s\nOnCalendar=*-*-* *:*:00 UTC\n", False),
        ("OnActiveSec=1s\nOnUnitInactiveSec=60s\nOnBootSec=1s\n", False),
        ("OnActiveSec=1s\nOnUnitInactiveSec=90s\n", False),
        ("OnActiveSec=1s\nOnUnitInactiveSec=60s\nOnUnitInactiveSec=60s\n", False),
    ),
)
def test_recovery_timer_binding_rejects_calendar_replays_and_schedule_drift(
    directives: str, accepted: bool,
) -> None:
    """原运行核验接受完整恢复策略，拒绝可重引入整分钟争用的额外触发及重复指令。"""
    from knowledge_base.adapters.governance.binding_probe_linux import _probe_timer_unit_v1

    unit = ("[Timer]\n" + directives + "AccuracySec=1s\nRandomizedDelaySec=0\n").encode()
    if accepted:
        _probe_timer_unit_v1(unit)
    else:
        with pytest.raises(BindingProbeFailure, match="timer unit"):
            _probe_timer_unit_v1(unit)


@pytest.mark.parametrize("key", ("0", "00", "١", "-", "%2F", "~1", "a/b"))
def test_binding_object_refs_preserve_literal_identity(key: str) -> None:
    """候选对象身份不作数组索引或 URL 二次解码，转义仅还原一次。"""
    marker = object()
    token = key.replace("~", "~0").replace("/", "~1")
    assert resolve_binding_object_ref_v1({"items": {key: marker}}, "#/items/" + token) is marker

@pytest.mark.parametrize("pointer", ("#", "/items", "#/items/0", "#/missing", "#/items/~2"))
def test_binding_object_refs_reject_arrays_and_invalid_paths(pointer: str) -> None:
    """运行时绑定只允许已登记对象，不扩展文档数组解析合同。"""
    with pytest.raises(ValueError):
        resolve_binding_object_ref_v1({"items": ["value"]}, pointer)


@pytest.mark.parametrize("payload", (b'{"a":{"x":1,"x":2}}', b'{"a":1e400}', b'{"a":NaN}', b'{"a":"\xff"}'))
def test_probe_and_launcher_json_boundaries_reject_invalid_input(payload: bytes) -> None:
    """关联入口统一拒绝重复键、溢出和无效 UTF-8，并保留各自异常类型。"""
    from knowledge_base.adapters.filesystem.version_baseline import _decode_json_object_v1
    from knowledge_base.adapters.governance.binding_probe import _decode_json_v1

    with pytest.raises(BindingProbeFailure):
        _decode_json_v1(payload)
    with pytest.raises(ValueError):
        linux_launcher_proofs._decode_json_v1(payload)
    with pytest.raises(ValueError):
        _decode_json_object_v1(payload)
    if os.name == "posix":
        from knowledge_base.adapters.execution import content_task_broker_host
        from knowledge_base.adapters.governance import binding_probe_linux

        with pytest.raises(BindingProbeFailure):
            binding_probe_linux._decode_json_v1(payload)
        with pytest.raises(ValueError):
            content_task_broker_host._decode_json_v1(payload)


@pytest.mark.parametrize(
    "binding_id",
    ("knowledge-local-command-launcher", "knowledge-project-service-image-digest"),
)
def test_probe_and_independent_launcher_verifier_agree_on_frozen_digest(
    binding_id: str,
) -> None:
    """两个独立实现对同一冻结候选输入得到相同摘要。"""

    document = json.loads(_candidate_bytes())
    binding = document["derived_bindings"][binding_id]
    digest_input = (
        _launcher_digest_input_v1(document, binding)
        if binding_id == "knowledge-local-command-launcher"
        else _launcher_artifact_image_digest_input_v1(document, binding)
    )
    probe_digest_input = (
        _probe_launcher_digest_input_v1(document, binding)
        if binding_id == "knowledge-local-command-launcher"
        else _probe_artifact_image_digest_input_v1(document, binding)
    )

    assert _probe_canonical_digest_v1(probe_digest_input) == _launcher_canonical_digest_v1(digest_input)


@pytest.mark.skipif(os.name != "posix", reason="Linux binding probe 使用 fcntl 和主机账号目录")
def test_linux_launcher_probe_requires_exact_root_access_change_commands() -> None:
    """候选合同遗漏现行发布命令时，Linux 主机探针必须拒绝。"""
    from knowledge_base.adapters.governance import binding_probe_linux

    document = json.loads(_candidate_bytes())
    contract = document["derived_bindings"]["knowledge-local-command-launcher"]["binding_contract"]
    direct_root = contract["direct_root_internal_contract"]
    expected_sets = [
        ["internal", "access-change-publish-due"],
    ]
    direct_root["exact_access_change_argument_sets"] = expected_sets
    binding_probe_linux._validate_launcher_contract_v1(contract)
    direct_root["exact_access_change_argument_sets"] = []
    with pytest.raises(BindingProbeFailure, match="root 访问变化命令集合"):
        binding_probe_linux._validate_launcher_contract_v1(contract)


@pytest.mark.parametrize(
    "field,value",
    (
        pytest.param("schema_version", True, id="boolean-is-not-version"),
        pytest.param("read_only", 1, id="integer-is-not-read-only"),
        pytest.param("field_names", ["schema_version", "endpoints"], id="missing-context-field"),
        pytest.param("owner_uid", 10034, id="different-owner"),
    ),
)
def test_control_binding_profile_requires_exact_json_values(
    field: str, value: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """冻结合同可被只读登记核验，类型替换或权限字段变化均拒绝。"""
    document = json.loads(_candidate_bytes())

    def reject_host_lookup(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("冻结挂载声明不应读取宿主当前的嵌入选择")

    monkeypatch.setattr(linux_launcher_proofs, "effective_candidate_v1", reject_host_lookup)
    linux_launcher_proofs._require_internal_maintenance_mount_profiles_v1(document)
    document["fixed_policies"]["local_command_access"]["service_endpoints_binding"][field] = value
    with pytest.raises(ValueError, match="控制端点只读绑定"):
        linux_launcher_proofs._require_internal_maintenance_mount_profiles_v1(document)


@pytest.mark.parametrize(
    "procedure_id,binding_id",
    (
        ("bind:knowledge-local-command-launcher:v1", "knowledge-local-command-launcher"),
        ("bind:knowledge-project-service-image-digest:v1", "knowledge-project-service-image-digest"),
        ("bind:docling-worker-image-digest:v1", "docling-worker-image-digest"),
    ),
)
def test_probe_result_and_published_validation_record_share_current_host_evidence(
    procedure_id: str,
    binding_id: str,
) -> None:
    """三项制品 procedure 均先发布与返回结果同源的规范 passed validation_record。"""

    candidate = _candidate_bytes()
    host = _Host(candidate)
    application = _BindingProbeApplicationV1(
        host=host,
        source_commit=_SOURCE_COMMIT,
        expected_launcher_digest=_SHA_B,
    )
    if binding_id == "knowledge-local-command-launcher":
        application.execute(_request(candidate, "bind:knowledge-project-service-image-digest:v1"))
        host.entrypoint_digests = [_SHA_A, _SHA_A, _SHA_A]
    result_bytes = application.execute(_request(candidate, procedure_id))

    result = json.loads(result_bytes)
    assert result_bytes == canonical_json_bytes_v1(result)
    assert set(result) == {
        "schema_version",
        "procedure_id",
        "frozen_input_digest",
        "provider_entrypoint_sha256",
        "source_commit",
        "runner_artifact_digest",
        "procedure_result",
        "inventory_digest",
    }
    inventory = dict(result)
    actual_inventory_digest = inventory.pop("inventory_digest")
    assert actual_inventory_digest == "sha256:" + sha256(canonical_json_bytes_v1(inventory)).hexdigest()
    assert host.published and host.published[-1][0] == binding_id
    validation_record = json.loads(host.published[-1][1])
    assert host.published[-1][1] == canonical_json_bytes_v1(validation_record)
    assert validation_record["evidence"] == result["procedure_result"]
    if binding_id == "knowledge-project-service-image-digest":
        assert result["source_commit"] == _SOURCE_COMMIT
        assert result["procedure_result"]["source_commit"] == _SOURCE_COMMIT
    elif binding_id == "docling-worker-image-digest":
        assert result["source_commit"] == _SOURCE_COMMIT
    assert validation_record["resolved_input_digest"] == result["frozen_input_digest"]
    assert validation_record["checked_at"] == "2026-08-30T09:10:11.123456Z"
    validation_record_body = dict(validation_record)
    record_digest = validation_record_body.pop("record_digest")
    assert record_digest == "sha256:" + sha256(canonical_json_bytes_v1(validation_record_body)).hexdigest()
    expected_calls = {
        "knowledge-local-command-launcher": (1, 1, 0),
        "knowledge-project-service-image-digest": (0, 1, 0),
        "docling-worker-image-digest": (0, 0, 1),
    }
    assert (host.launcher_calls, host.image_calls, host.docling_calls) == expected_calls[binding_id]


@pytest.mark.parametrize("procedure_id", (
    "bind:knowledge-local-command-launcher:v1",
    "bind:knowledge-project-service-image-digest:v1", "bind:docling-worker-image-digest:v1",
))
def test_runtime_artifact_check_reuses_installation_without_rehash_or_redating(
    procedure_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """日常任务复核原安装身份，不重读资产或把旧核验时间改成现在。"""
    candidate = _candidate_bytes()
    host = _Host(candidate)
    application = _BindingProbeApplicationV1(
        host=host, source_commit=_SOURCE_COMMIT,
        expected_launcher_digest=_SHA_B,
    )
    if procedure_id == "bind:knowledge-local-command-launcher:v1":
        application.execute(_request(candidate, "bind:knowledge-project-service-image-digest:v1"))
        host.entrypoint_digests = [_SHA_A, _SHA_A, _SHA_A]
    installation = json.loads(application.execute(_request(candidate, procedure_id)))
    before = list(host.published)
    calls = (host.image_calls, host.docling_calls)
    previous_checked_at = host.utc_now()
    monkeypatch.setattr(host, "utc_now", lambda: previous_checked_at + timedelta(days=30))
    host.entrypoint_digests = [_SHA_A, _SHA_A]
    request = {**json.loads(_request(candidate, procedure_id)), "verification_scope": "runtime"}
    runtime = json.loads(application.execute(canonical_json_bytes_v1(request)))
    assert runtime["procedure_result"] == installation["procedure_result"]
    assert host.published == before
    assert (host.image_calls, host.docling_calls) == calls


@pytest.mark.parametrize("field", ("candidate_lock_digest", "version_manifest_digest", "verifier_identity_digest",
                                  "resolved_input_digest", "record_digest", "outcome"))
def test_runtime_artifact_check_rejects_changed_installation_identity(field: str) -> None:
    """原安装记录的候选、输入、探针或内容身份变化均不能作为当前运行依据。"""
    candidate = _candidate_bytes()
    host = _Host(candidate)
    procedure = "bind:knowledge-project-service-image-digest:v1"
    application = _BindingProbeApplicationV1(
        host=host, source_commit=_SOURCE_COMMIT,
        expected_launcher_digest=_SHA_B,
    )
    application.execute(_request(candidate, procedure))
    binding, raw = host.published[-1]
    record = json.loads(raw)
    record[field] = "failed" if field == "outcome" else "sha256:" + "0" * 64
    host.published[-1] = binding, canonical_json_bytes_v1(record)
    host.entrypoint_digests = [_SHA_A, _SHA_A]
    with pytest.raises(BindingProbeFailure) as caught:
        application.execute(canonical_json_bytes_v1({
            **json.loads(_request(candidate, procedure)), "verification_scope": "runtime",
        }))
    causes = failure_location_record_v1(caught.value)["causes"]
    assert isinstance(causes, list)
    assert all(cause["exception_type"] != "BindingEvidenceMismatch" for cause in causes)
    assert host.image_calls == 1


@pytest.mark.parametrize("field", ("installation_dependency_digest", "effective_authorization_digest"))
def test_verified_launcher_record_reports_changed_evidence(field: str) -> None:
    """依赖或授权实际变化仍拒绝，并与记录损坏、探针执行异常区分。"""
    candidate = _candidate_bytes()
    host = _Host(candidate)
    application = _BindingProbeApplicationV1(
        host=host, source_commit=_SOURCE_COMMIT,
        expected_launcher_digest=_SHA_B,
    )
    launcher = "bind:knowledge-local-command-launcher:v1"
    for procedure in ("bind:knowledge-project-service-image-digest:v1", launcher):
        host.entrypoint_digests = [_SHA_A] * 3
        application.execute(_request(candidate, procedure))
    host.launcher_evidence_overrides[field] = _SHA_B
    host.entrypoint_digests = [_SHA_A] * 3
    with pytest.raises(BindingProbeFailure) as caught:
        application.execute(canonical_json_bytes_v1({
            **json.loads(_request(candidate, launcher)), "verification_scope": "runtime",
        }))
    causes = failure_location_record_v1(caught.value)["causes"]
    assert isinstance(causes, list)
    assert any(cause["exception_type"] == "BindingEvidenceMismatch" for cause in causes)
    assert len(host.published) == 2


@pytest.mark.parametrize(
    "payload",
    (
        _CALLER_EVIDENCE_REQUEST,
        _NONCANONICAL_REQUEST,
        _DUPLICATE_PROCEDURE_REQUEST,
    ),
)
def test_probe_rejects_caller_evidence_noncanonical_and_duplicate_fields(payload: bytes) -> None:
    """任何第三字段、换行包装或重复键都不得到达基线、宿主取证和验证记录发布。"""

    host = _Host(_candidate_bytes())
    with pytest.raises(BindingProbeFailure):
        _BindingProbeApplicationV1(
            host=host,
            source_commit=_SOURCE_COMMIT,
            expected_launcher_digest=_SHA_B,
        ).execute(payload)
    assert not host.published
    assert (host.launcher_calls, host.image_calls, host.docling_calls) == (0, 0, 0)


def test_probe_rejects_unimplemented_registry_procedure_without_dispatch() -> None:
    """候选 registry 中未由当前制品实现的 procedure 必须未知即失败关闭。"""

    candidate = _candidate_bytes()
    host = _Host(candidate)
    request = canonical_json_bytes_v1(
        {
            "procedure_id": "bind:knowledge-runtime-firewall:v1",
            "frozen_input_digest": _SHA_A,
        }
    )
    with pytest.raises(BindingProbeFailure, match="当前 provider"):
        _BindingProbeApplicationV1(
            host=host,
            source_commit=_SOURCE_COMMIT,
            expected_launcher_digest=_SHA_B,
        ).execute(request)
    assert not host.published


def test_calibration_request_selects_authoritative_inputs_without_caller_evidence() -> None:
    """校准只选择四个权威引用；路径、预制结果和调用者安装摘要都不能替代服务端读取。"""
    selection = {"space_ref": "0193d344-9a10-7000-8000-000000000001",
                 "knowledge_version_ref": "0193d344-9a10-7000-8000-000000000002",
                 "dataset_ref": "0193d344-9a10-7000-8000-000000000003", "definition_digest": _SHA_A}
    request = {"procedure_id": "bind:first-release-sufficiency-thresholds:v1", "calibration": selection}
    assert _parse_request_v1(canonical_json_bytes_v1(request)) == request
    for field in ("frozen_input_digest", "evidence", "path"):
        with pytest.raises(BindingProbeFailure):
            _parse_request_v1(canonical_json_bytes_v1({**request, field: _SHA_B}))
    with pytest.raises(ValueError):
        _parse_request_v1(canonical_json_bytes_v1({**request, "calibration": {**selection, "evidence": {}}}))


def test_runtime_batch_preserves_individual_proofs_and_rejects_mutation() -> None:
    """组合只读核验与逐项结果一致；重复、安装请求及部分错误均不能写入安装记录。"""
    candidate = _candidate_bytes()
    host = _Host(candidate)
    application = _BindingProbeApplicationV1(
        host=host, source_commit=_SOURCE_COMMIT,
        expected_launcher_digest=_SHA_B,
    )
    procedures = ("bind:knowledge-project-service-image-digest:v1", "bind:knowledge-local-command-launcher:v1")
    requests: list[dict[str, object]] = []
    expected: list[object] = []
    for procedure in procedures:
        host.entrypoint_digests = [_SHA_A] * 3
        request = _request(candidate, procedure)
        expected.append(json.loads(application.execute(request)))
        requests.append({**json.loads(request), "verification_scope": "runtime"})
    published = list(host.published)
    host.entrypoint_digests = [_SHA_A] * 4
    assert json.loads(application.execute(canonical_json_bytes_v1({"requests": requests}))) == {"results": expected}
    assert host.published == published
    for invalid in ([], [requests[0], requests[0]], [{**requests[0], "verification_scope": "installation"}],
                    [requests[0], json.loads(_request(candidate, procedures[1]))]):
        with pytest.raises(BindingProbeFailure):
            application.execute(canonical_json_bytes_v1({"requests": invalid}))
        assert host.published == published
    host.entrypoint_digests = [_SHA_A] * 4
    with pytest.raises(BindingProbeFailure, match="输入摘要"):
        application.execute(canonical_json_bytes_v1({
            "requests": [requests[0], {**requests[1], "frozen_input_digest": _SHA_A}],
        }))
    assert host.published == published


def test_probe_rejects_self_digest_mismatch_before_validation_record_publish() -> None:
    """provider procedure 执行期间原地替换时不得留下可确认并写入正式结果的 validation_record。"""

    candidate = _candidate_bytes()
    host = _Host(candidate)
    host.entrypoint_digests = [_SHA_A, _SHA_B]
    with pytest.raises(BindingProbeFailure, match="procedure 执行期间变化"):
        _BindingProbeApplicationV1(
            host=host,
            source_commit=_SOURCE_COMMIT,
            expected_launcher_digest=_SHA_B,
        ).execute(_request(candidate, "bind:knowledge-project-service-image-digest:v1"))
    assert not host.published


def test_probe_validation_record_publish_rechecks_entrypoint_before_formal_name() -> None:
    """入口在第二次检查后被替换时，发布边界必须拒绝创建绑定验证记录。"""

    candidate = _candidate_bytes()
    host = _Host(candidate)
    host.publish_entrypoint_digest = _SHA_B
    with pytest.raises(BindingProbeFailure, match="发布前发生变化"):
        _BindingProbeApplicationV1(
            host=host,
            source_commit=_SOURCE_COMMIT,
            expected_launcher_digest=_SHA_B,
        ).execute(_request(candidate, "bind:knowledge-project-service-image-digest:v1"))
    assert not host.published


def test_probe_removes_exact_published_validation_record_when_final_entrypoint_check_changes() -> None:
    """正式换名后的最终入口复核失败时，不得留下本次 passed 验证记录。"""

    candidate = _candidate_bytes()
    host = _Host(candidate)
    host.entrypoint_digests = [_SHA_A, _SHA_A, _SHA_B]
    with pytest.raises(BindingProbeFailure, match="绑定验证记录发布期间变化"):
        _BindingProbeApplicationV1(
            host=host,
            source_commit=_SOURCE_COMMIT,
            expected_launcher_digest=_SHA_B,
        ).execute(_request(candidate, "bind:knowledge-project-service-image-digest:v1"))
    assert not host.published
    assert len(host.retracted) == 1


@pytest.mark.skipif(os.name != "posix", reason="生产 binding probe 仅支持 Linux")
def test_project_image_build_inputs_require_exact_internal_module_codes() -> None:
    """项目镜像不得遗漏、增补或重排七项内部模块职责。"""

    from knowledge_base.adapters.governance import binding_probe_linux

    document = json.loads(_candidate_bytes())
    build_inputs = document["derived_bindings"]["knowledge-project-service-image-digest"]["build_inputs"]
    expected_base_image = build_inputs["base_image"]
    binding_probe_linux._validate_project_build_inputs_v1(
        build_inputs,
        expected_base_image=expected_base_image,
    )

    changed = dict(build_inputs)
    changed["internal_module_codes"] = [*build_inputs["internal_module_codes"], "unknown_module"]
    with pytest.raises(BindingProbeFailure, match="build_inputs"):
        binding_probe_linux._validate_project_build_inputs_v1(
            changed,
            expected_base_image=expected_base_image,
        )


@pytest.mark.skipif(os.name != "posix", reason="生产 binding probe 仅支持 Linux")
@pytest.mark.parametrize(("recipe", "binding"), [
    ("Dockerfile.project-service", "knowledge-project-service-image-digest"),
    ("Dockerfile.docling-worker", "docling-worker-image-digest"),
])
def test_project_image_base_identity_comes_from_actual_containerfile(recipe: str, binding: str) -> None:
    """基础镜像身份从实际 Containerfile 读取并与候选绑定核对，不维护独立常量。"""

    from knowledge_base.adapters.governance import binding_probe_linux

    build_inputs = json.loads(_candidate_bytes())["derived_bindings"][binding]["build_inputs"]
    containerfile = (ROOT / "deploy/knowledge_base" / recipe).read_bytes()
    assert b"FROM --platform=" not in containerfile
    base = binding_probe_linux._containerfile_base_image_v1(containerfile)
    validate = (binding_probe_linux._validate_docling_build_inputs_v1 if recipe == "Dockerfile.docling-worker"
                else binding_probe_linux._validate_project_build_inputs_v1)
    validate(build_inputs, expected_base_image=base)
    with pytest.raises(BindingProbeFailure, match="必须只有一个 FROM"):
        binding_probe_linux._containerfile_base_image_v1(containerfile + b"\nFROM scratch\n")
    expected = f"FROM {base['reference']}@{base['linux_amd64_manifest_digest']}".encode()
    for invalid in (expected.split(b"@")[0], expected.replace(b"FROM ", b"FROM --platform=linux/arm64 ")):
        with pytest.raises(BindingProbeFailure, match="基础镜像身份无效"):
            binding_probe_linux._containerfile_base_image_v1(invalid)


@pytest.mark.skipif(os.name != "posix", reason="生产 binding probe 仅支持 Linux")
def test_docling_component_identity_comes_from_exact_candidate_map_key() -> None:
    """组件 ID 由已冻结的 JSON Pointer 键给出，不要求值内重复一个不存在的字段。"""

    from knowledge_base.adapters.governance import binding_probe_linux
    from knowledge_base.adapters.governance.binding_probe import _docling_locked_inputs_v1

    document = json.loads(_candidate_bytes())
    binding = document["derived_bindings"]["docling-worker-image-digest"]
    component, _models = _docling_locked_inputs_v1(document, binding)

    assert "component_id" not in component
    wheels, version = binding_probe_linux._locked_docling_wheels_v1(component)
    assert version == "2.146.0"
    artifact = component["artifact"]
    assert isinstance(artifact, dict)
    wheel_resolution = artifact["wheel_resolution"]
    assert isinstance(wheel_resolution, dict)
    wheel_count = wheel_resolution["wheel_count"]
    assert isinstance(wheel_count, int)
    assert len(wheels) == wheel_count


@pytest.mark.skipif(os.name != "posix", reason="生产 binding probe 仅支持 Linux")
def test_oci_runtime_config_requires_the_actual_build_manifest_digest() -> None:
    """任意合法 SHA 标签不能替代同次保留并重验的构建 manifest 摘要。"""

    from knowledge_base.adapters.governance import binding_probe_linux

    labels = {
        "com.lyraflock-kb.image-code": "docling-worker",
        "com.lyraflock-kb.build-input-manifest-digest": _SHA_A,
        "com.lyraflock-kb.project-runtime-wheel-sha256": _SHA_B,
    }
    config = canonical_json_bytes_v1(
        {
            "architecture": "amd64",
            "os": "linux",
            "config": {
                "User": "10021:10021",
                "Entrypoint": [
                    "/usr/local/bin/python",
                    "-m",
                    "knowledge_base.workers.document_parser_once",
                ],
                "Cmd": [],
                "Labels": labels,
            },
            "rootfs": {"type": "layers", "diff_ids": [_SHA_A]},
        }
    )
    binding_probe_linux._validate_oci_runtime_config_v1(
        config,
        image_code="docling-worker",
        layer_count=1,
        expected_build_input_manifest_digest=_SHA_A,
        expected_runtime_wheel_digest=_SHA_B,
    )
    labels["com.lyraflock-kb.build-input-manifest-digest"] = "sha256:" + "d" * 64
    changed = json.loads(config)
    changed["config"]["Labels"] = labels
    with pytest.raises(BindingProbeFailure, match="运行身份"):
        binding_probe_linux._validate_oci_runtime_config_v1(
            canonical_json_bytes_v1(changed),
            image_code="docling-worker",
            layer_count=1,
            expected_build_input_manifest_digest=_SHA_A,
            expected_runtime_wheel_digest=_SHA_B,
        )


def test_caller_runner_uses_shared_trusted_ancestor_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """调用侧执行前后都从入口逐级核对到根目录，而非只让 probe 自证。"""

    calls: list[Path] = []

    def trusted(path: Path, *, mode: int, maximum_bytes: int) -> bytes:
        calls.append(path)
        assert (mode, maximum_bytes) == (0o750, 8_388_608)
        return b"fixed-provider"

    monkeypatch.setattr(linux_launcher_proofs, "read_trusted_root_regular_v1", trusted)

    def communicate(_process: object, *, input_bytes: bytes, **_limits: object) -> subprocess.CompletedProcess[bytes]:
        assert input_bytes == b"{}"
        return subprocess.CompletedProcess((), 0, b"{}", b"")

    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: nullcontext(object()))
    monkeypatch.setattr(
        "knowledge_base.adapters.execution.launcher_host_observation.communicate_host_process_v1", communicate,
    )
    raw, digest = linux_launcher_proofs.run_binding_probe_v1(b"{}")
    assert raw == b"{}"
    assert digest == "sha256:" + sha256(b"fixed-provider").hexdigest()
    assert [path.as_posix() for path in calls] == [BINDING_PROBE_TARGET.as_posix()] * 2


@pytest.mark.parametrize("response", ("evidence", "raw", "extra", "oversize", "wrong_exit"))
def test_probe_failure_classification_accepts_only_bounded_diagnostics(
    monkeypatch: pytest.MonkeyPatch, response: str,
) -> None:
    """只映射固定安全位置记录；原始输出、附加字段及不匹配退出状态不能伪装成证据变化。"""
    try:
        raise BindingEvidenceMismatch("sensitive-path-and-token")
    except BindingEvidenceMismatch as error:
        record = failure_location_record_v1(error)
    if response == "extra":
        record["message"] = "sensitive-path-and-token"
    stderr = (b"sensitive-path-and-token" if response == "raw" else
              b"x" * 4097 if response == "oversize" else canonical_json_bytes_v1(record))
    monkeypatch.setattr(linux_launcher_proofs, "read_trusted_root_regular_v1", lambda *_a, **_kw: b"fixed-provider")

    def communicate(_process: object, *, input_bytes: bytes, **_limits: object) -> subprocess.CompletedProcess[bytes]:
        assert input_bytes == b"{}"
        return subprocess.CompletedProcess((), 1 if response == "wrong_exit" else 78, b"", stderr)

    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: nullcontext(object()))
    monkeypatch.setattr(
        "knowledge_base.adapters.execution.launcher_host_observation.communicate_host_process_v1", communicate,
    )
    expected = BindingEvidenceMismatch if response == "evidence" else linux_launcher_proofs.BindingProbeExecutionFailure
    with pytest.raises(expected) as caught:
        linux_launcher_proofs.run_binding_probe_v1(b"{}")
    assert "sensitive" not in str(caught.value)
    assert "sensitive" not in json.dumps(failure_location_record_v1(caught.value))


@pytest.mark.skipif(os.name != "posix", reason="宿主探针的非阻塞管道使用 POSIX selector")
@pytest.mark.parametrize("stream", (1, 2))
def test_binding_probe_rejects_oversized_output_without_waiting_for_exit(
    monkeypatch: pytest.MonkeyPatch, stream: int,
) -> None:
    """有限输出超限后子进程继续等待，调用方须因容量拒绝而非等待退出或耗尽期限。"""
    maximum = 16384
    popen = subprocess.Popen
    code = ("import os,sys,threading;sys.stdin.buffer.read();"
            f"os.write({stream}, b'x' * {maximum + 1});threading.Event().wait()")
    monkeypatch.setattr(linux_launcher_proofs, "_MAX_PROBE_BYTES", maximum)
    monkeypatch.setattr(linux_launcher_proofs, "read_trusted_root_regular_v1", lambda *_a, **_kw: b"fixed-provider")
    monkeypatch.setattr(subprocess, "Popen", lambda _argv, **kwargs: popen(
        (sys.executable, "-IBS", "-c", code), **kwargs,
    ))
    with pytest.raises(linux_launcher_proofs.BindingProbeExecutionFailure) as caught:
        linux_launcher_proofs.run_binding_probe_v1(b"{}", timeout_seconds=5)
    assert isinstance(caught.value.__cause__, ValueError)
    assert str(caught.value.__cause__) == "host_query_output_limit"


@pytest.fixture(scope="module")
def installed_probe(
    host_candidate_wheel: CandidateWheel, real_kbctl_launcher_artifact: KbctlLaunchInstallArtifactV1,
) -> BindingProbeInstallArtifactV1:
    """用同一选定 wheel 和实际 launcher 生成探针，供成员核对及 Linux 执行共用。"""
    return build_binding_probe_install_artifact_v1(
        ROOT, source_commit=_SOURCE_COMMIT,
        candidate_wheel=host_candidate_wheel, launcher=real_kbctl_launcher_artifact,
    )


def test_binding_probe_builder_binds_actual_launcher_from_same_wheel(
    host_candidate_wheel: CandidateWheel,
    real_kbctl_launcher_artifact: KbctlLaunchInstallArtifactV1,
    installed_probe: BindingProbeInstallArtifactV1,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """归档绑定选定 wheel 的基线、提交和实际 launcher，成员顺序不影响制品字节。"""
    launcher_digest = "sha256:" + sha256(real_kbctl_launcher_artifact.content).hexdigest()
    assert installed_probe.target == BINDING_PROBE_TARGET
    assert (installed_probe.owner_uid, installed_probe.owner_gid, installed_probe.mode) == (0, 0, 0o750)
    identity = "knowledge_base/adapters/governance/_binding_probe_build_identity.py"
    manifest = "knowledge_base/adapters/postgres/baseline/manifest.json"
    with zipfile.ZipFile(io.BytesIO(installed_probe.content)) as archive:
        names = set(archive.namelist())
        sources = {name for name in names if name.endswith(".py")}
        assert {name[:-1] for name in names if name.endswith(".pyc")} == sources
        assert "knowledge_base/adapters/execution/linux_launcher.py" not in names
        assert all("site-packages" not in name and not name.endswith(".pth") for name in names)
        assert archive.read(manifest) == host_candidate_wheel.read_member(manifest)
        assert archive.read(identity) == (
            f'SOURCE_COMMIT = "{_SOURCE_COMMIT}"\n'
            f'EXPECTED_KBCTL_LAUNCH_SHA256 = "{launcher_digest}"\n'
        ).encode("ascii")
        members = tuple(
            (info.filename, archive.read(info)) for info in reversed(archive.infolist())
            if not info.filename.endswith(".pyc") and info.filename not in {"__main__.py", identity}
        )

    assert probe_artifact_builder._assemble_binding_probe_install_artifact_v1(
        members, source_commit=_SOURCE_COMMIT,
        launcher_digest=launcher_digest,
    ) == installed_probe

    monkeypatch.setattr(
        probe_artifact_builder, "_wheel_source_reader_v1", lambda *_args: pytest.fail("身份拒绝须先于读取"),
    )
    for source_commit, reason in (
        ("f" * 40, "提交身份不一致"),
        ("not-a-commit", "source_commit 必须"),
    ):
        with pytest.raises(ValueError, match=reason):
            build_binding_probe_install_artifact_v1(
                ROOT, source_commit=source_commit,
                candidate_wheel=host_candidate_wheel, launcher=real_kbctl_launcher_artifact,
            )


@pytest.mark.skipif(sys.platform != "linux", reason="探针入口依赖 Linux 文件系统与身份接口")
def test_installed_binding_probe_executes_and_imports_in_isolation(
    tmp_path: Path, installed_probe: BindingProbeInstallArtifactV1,
) -> None:
    """有固定宿主解释器时由内核启动，否则用本机 Python 按制品声明的标志执行同一归档。"""
    executable = tmp_path / "kb-binding-probe"
    executable.write_bytes(installed_probe.content)
    executable.chmod(0o750)
    with executable.open("rb") as stream:
        shebang, options = stream.readline().decode("ascii").split()
    assert shebang == f"#!{HOST_PYTHON312_EXECUTABLE_PATH}"
    assert options == "-IBSXpycache_prefix=/dev/null"
    python = str(HOST_PYTHON312_EXECUTABLE_PATH)
    command: tuple[str, ...] = (str(executable),)
    if not Path(python).is_file():
        python = sys.executable
        command = (python, options, str(executable))
    completed = subprocess.run(
        (*command, "--evidence", "/tmp/caller.json"), input=b"{}", capture_output=True, check=False,
        env={"PYTHONPATH": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )
    assert (completed.returncode, completed.stdout, completed.stderr) == (78, b"", b"")
    loaded = subprocess.run(
        (python, "-I", "-B", "-S", "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
         "from knowledge_base.adapters.governance.binding_probe_linux import LinuxBindingProbeHostV1 as host; "
         "from knowledge_base.adapters.embedding_profile import packaged_embedding_profile_v1; "
         "packaged_embedding_profile_v1(); "
         "assert sys.modules[host.__module__].__file__.startswith(sys.argv[1] + '/')", str(executable)),
        capture_output=True, check=False, cwd=tmp_path,
    )
    assert loaded.returncode == 0, loaded.stderr
