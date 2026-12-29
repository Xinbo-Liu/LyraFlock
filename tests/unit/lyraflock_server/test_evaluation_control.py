"""校准控制入口读取真实候选配置，有限小数不受业务报文整数限制影响。"""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
from deploy.workbench_host import evaluation_control
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.governance.control import OperationCommandTypeV1
from knowledge_base.ports.evaluation_storage import EvaluationRunRecordV1
from tests.repository_test_support import REPOSITORY_ROOT
from tests.unit.knowledge_base.agent_tools.query_support import _NOW
from tests.unit.knowledge_base.evaluation._evaluation_aggregation_test_support import _policy, _target
from tests.unit.knowledge_base.evaluation._evaluation_dataset_test_support import (
    _model_binding,
    _ref,
    _stored_definition,
)


@pytest.mark.parametrize("action", ("prepare", "observe", "finish_unstarted", "read_finished"))
def test_evaluation_host_uses_actual_space_organization_and_preserves_original_actor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, action: str,
) -> None:
    """已验证安装与任务替身只截住 I/O；执行与恢复均按空间组织读取目录，并保留原操作者身份。"""
    installation = SimpleNamespace(data_root=tmp_path, organization_context_ref="bootstrap-organization")
    task = SimpleNamespace(operation_ref=_ref(701), candidate_lock_digest="sha256:" + "a" * 64)
    runs, operations = AsyncMock(), AsyncMock()
    operations.read_operation_status.return_value = SimpleNamespace(
        operation_ref=task.operation_ref, space_ref=_ref(1),
        command_type=OperationCommandTypeV1.KNOWLEDGE_VERSION_EVALUATE)
    monkeypatch.setattr(evaluation_control, "_bind_installed_control",
                        lambda *_args, **_kwargs: (installation, PRODUCTION_DEPLOYMENT_PATHS_V1, task, runs))
    monkeypatch.setattr(evaluation_control, "PostgresControlOperationRepository", lambda **_kwargs: operations)
    publications = AsyncMock()
    monkeypatch.setattr(evaluation_control, "PostgresPublicationRepositoryV1", lambda **_kwargs: publications)
    monkeypatch.setattr(evaluation_control, "PostgresEvaluationDefinitionRepositoryV1", lambda **_kwargs: AsyncMock())
    @asynccontextmanager
    async def accounts(_installation: object) -> AsyncIterator[object]:
        assert _installation is installation
        yield object()

    monkeypatch.setattr(evaluation_control, "open_account_reader", accounts)
    load_actor = AsyncMock(return_value=SimpleNamespace(organization_context_ref="platform-organization",
        scope_refs=frozenset({"knowledge.platform.admin"})))
    catalog = AsyncMock()
    catalog.scope.return_value = KnowledgeScopeV1(
        KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "second-organization", use_context="general_assistance"
    )
    monkeypatch.setattr(evaluation_control, "PostgresMaterialPreviewCatalogV1", lambda **_kwargs: catalog)
    monkeypatch.setattr(evaluation_control, "load_workbench_operation_actor_v1", load_actor)
    request = {"action": action, "implementation_artifact_digest": "sha256:" + "b" * 64}
    # 到存储调用为止即中止，不为本用例伪造正文、运行或评测结果。
    if action == "prepare":
        read = runs.read_execution_descriptor
    else:
        name = {"observe": "_read_status", "finish_unstarted": "_finish_unstarted",
                "read_finished": "_read_bound_run"}[action]
        read = AsyncMock()
        monkeypatch.setattr(evaluation_control, name, read)
        monkeypatch.setattr(evaluation_control, "_read_frame", AsyncMock(return_value=request))
    read.side_effect = RuntimeError("stop_at_shared_storage")

    async def execute() -> None:
        if action == "prepare":
            async with AsyncExitStack() as stack:
                await evaluation_control.prepare_workbench_evaluation_control_v1(
                    request, stack, installation_file=tmp_path / "bound-installation.json",
                )
        else:
            await evaluation_control.run_workbench_evaluation_control_v1(
                AsyncMock(), AsyncMock(), installation_file=tmp_path / "bound-installation.json",
            )

    with pytest.raises(RuntimeError, match="stop_at_shared_storage"):
        asyncio.run(execute())
    catalog.scope.assert_awaited_once_with(space_ref=_ref(1), organization_context_ref="platform-organization",
                                         effective_scope_refs=("knowledge.platform.admin",))
    assert read.await_count == 1
    if action == "prepare":
        assert read.await_args.kwargs["organization_context_ref"] == "second-organization"
    else:
        assert read.await_args.args[3] == "second-organization"
    assert load_actor.await_args is not None
    load_actor.assert_awaited_once_with(
        load_actor.await_args.args[0], operations, publications, operation_ref=task.operation_ref,
    )


@pytest.mark.parametrize("invalid", [None, "digest", "duplicate", "nonfinite", "shape"])
def test_calibration_reads_bound_candidate_configuration(
    monkeypatch: pytest.MonkeyPatch, invalid: str | None,
) -> None:
    """真实候选的小数可读取；错配摘要、重复键、非有限数和错误根类型不能进入校准。"""
    raw = (REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json").read_bytes()
    expected = json.loads(raw)["fixed_policies"]["sufficiency"]
    if invalid in {"duplicate", "nonfinite", "shape"}:
        raw = {"duplicate": b'{"fixed_policies":{},"fixed_policies":{}}',
               "nonfinite": b'{"fixed_policies":{"sufficiency":{"threshold":NaN}}}',
               "shape": b'[]'}[invalid]
    digest = "sha256:" + hashlib.sha256(raw if invalid != "digest" else b"other").hexdigest()

    def read(path: Path, **_keywords: object) -> bytes:
        assert path == Path("/etc/lyraflock-kb/candidate-lock.json")
        return raw

    monkeypatch.setattr(evaluation_control, "read_trusted_root_regular_v1", read)
    if invalid is None:
        assert evaluation_control._read_calibration_sufficiency(PRODUCTION_DEPLOYMENT_PATHS_V1, digest) == expected
    else:
        with pytest.raises(ValueError):
            evaluation_control._read_calibration_sufficiency(PRODUCTION_DEPLOYMENT_PATHS_V1, digest)


@pytest.mark.parametrize(
    "changed", (None, "operation", "command", "build_command", "space", "version", "dataset", "revision"),
)
def test_status_resolves_space_from_original_operation(changed: str | None) -> None:
    """独立读回只接受原评测操作、组织内运行和原版本定义；构建身份不能替代评测身份。"""
    definition, target = _stored_definition({}), _target()
    payload = {"knowledge_version_ref": target.knowledge_version_ref,
               "built_access_revision": target.built_access_revision,
               "evaluation_dataset_ref": definition.dataset_ref,
               "evaluation_definition_digest": definition.identity_digest}
    # 控制库替身只替代两次读取；返回字段取真实目标和策略，身份核验使用正式实现。
    task = AsyncMock(outbox_ref=_ref(700), operation_ref=_ref(701),
                     candidate_lock_digest=target.implementation_lock_digest)
    task.task_input_object = lambda: dict(payload)
    operation = SimpleNamespace(operation_ref=_ref(702) if changed == "operation" else task.operation_ref,
        space_ref=target.space_ref, command_type=OperationCommandTypeV1.KNOWLEDGE_VERSION_EVALUATE)
    if changed == "command":
        operation.command_type = OperationCommandTypeV1.SPACE_REGISTER
    elif changed == "build_command":
        operation.command_type = OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD
    target = type(target).for_build(
        space_ref=_ref(999) if changed == "space" else target.space_ref,
        knowledge_version_ref=_ref(999) if changed == "version" else target.knowledge_version_ref,
        built_access_revision=2 if changed == "revision" else target.built_access_revision,
        build_input_digest=target.build_input_digest, retrieval_manifest_digest=target.retrieval_manifest_digest,
        implementation_artifact_digest=target.implementation_artifact_digest,
        implementation_lock_digest=target.implementation_lock_digest,
    )
    run = SimpleNamespace(target=target, dataset_ref=_ref(999) if changed == "dataset" else definition.dataset_ref,
        definition_digest=definition.identity_digest, authority_source="workbench", run_ref=task.outbox_ref,
        policy_canonical_bytes=_policy(), execution_finished_at=None, failure_code=None, resources=None)
    operations, runs = AsyncMock(), AsyncMock()
    operations.read_operation_status.return_value = operation
    runs.read_run.return_value = run
    pending = evaluation_control._read_status(runs, operations, task, "test", target.implementation_artifact_digest)
    if changed is None:
        result = asyncio.run(pending)
        assert result["run_ref"] == task.outbox_ref
        runs.read_run.assert_awaited_once_with(run_ref=task.outbox_ref, space_ref=operation.space_ref,
                                              organization_context_ref="test")
    else:
        with pytest.raises(ValueError, match="evaluation_run_identity_conflict"):
            asyncio.run(pending)


@pytest.mark.parametrize("finished", (True, False))
def test_receipt_recovery_reads_finished_original_definition_without_writes(finished: bool) -> None:
    """恢复只返回原运行和定义摘要；未结束的记录拒绝，不调用执行、结束或逐轴读取。"""
    definition, target = _stored_definition({}), _target()
    run = SimpleNamespace(target=target, dataset_ref=definition.dataset_ref,
        definition_digest=definition.identity_digest, authority_source="workbench", run_ref=_ref(700),
        policy_canonical_bytes=_policy(), execution_finished_at=_NOW if finished else None,
        failure_code=None, resources=None)
    definitions = AsyncMock()
    definitions.read_definition.return_value = definition
    # 故障注入替身：只提供原运行投影读取的字段；定义解析和元数据投影保持正式实现。
    record = cast(EvaluationRunRecordV1, run)
    task = AsyncMock(spec=OneShotTaskInputV1)
    task.task_input_object.return_value = {"model_binding": _model_binding().to_canonical_object()}
    pending = evaluation_control._finished_run_evidence(record, "test", definitions, task)
    if not finished:
        with pytest.raises(ValueError, match="observations_not_finished"):
            asyncio.run(pending)
        definitions.read_definition.assert_not_awaited()
    else:
        result = asyncio.run(pending)
        assert result["metadata"] == evaluation_control._run_status(record)
        assert result["dataset_identity_digest"] == json.loads(definition.manifest_canonical_bytes)[
            "dataset_identity_digest"]
        definitions.read_definition.assert_awaited_once_with(space_ref=target.space_ref,
            organization_context_ref="test", dataset_ref=definition.dataset_ref,
            definition_digest=definition.identity_digest)


@pytest.mark.parametrize("changed", (None, "observations", "resource", "completed"))
def test_unstarted_failure_only_finishes_empty_original_run(changed: str | None) -> None:
    """数据库替身只替代 I/O；已有结果或资源拒绝改写，空运行关闭可重复读取且不重新开始评测。"""
    definition, target = _stored_definition({}), _target()
    task = AsyncMock(outbox_ref=_ref(700), operation_ref=_ref(701),
                     candidate_lock_digest=target.implementation_lock_digest)
    task.task_input_object = lambda: {"model_binding": _model_binding().to_canonical_object(),
        "knowledge_version_ref": target.knowledge_version_ref,
        "built_access_revision": target.built_access_revision, "evaluation_dataset_ref": definition.dataset_ref,
        "evaluation_definition_digest": definition.identity_digest}
    operation = SimpleNamespace(operation_ref=task.operation_ref, space_ref=target.space_ref,
                                command_type=OperationCommandTypeV1.KNOWLEDGE_VERSION_EVALUATE)
    run = SimpleNamespace(target=target, dataset_ref=definition.dataset_ref,
        definition_digest=definition.identity_digest, authority_source="workbench", run_ref=task.outbox_ref,
        policy_canonical_bytes=_policy(), execution_finished_at=_NOW if changed == "completed" else None,
        failure_code=None, resources=object() if changed == "resource" else None)
    operations, runs, definitions = AsyncMock(), AsyncMock(), AsyncMock()
    operations.read_operation_status.return_value = operation
    runs.read_run.return_value = run
    runs.read_page.return_value = ((object(),) if changed == "observations" else (), None)
    definitions.read_definition.return_value = definition
    async def finish(**_arguments: object) -> None:
        run.failure_code, run.execution_finished_at = "evaluation_preparation_failed", _NOW
    runs.finish.side_effect = finish
    async def scenario() -> None:
        result = await evaluation_control._finish_unstarted(
            runs, operations, task, "test", target.implementation_artifact_digest, definitions)
        descriptor = result["descriptor"]
        assert isinstance(descriptor, dict) and descriptor["run_ref"] == task.outbox_ref
    if changed is not None:
        with pytest.raises(ValueError, match="evaluation_unstarted_run_conflict"):
            asyncio.run(scenario())
        runs.finish.assert_not_awaited()
    else:
        asyncio.run(scenario())
        asyncio.run(scenario())
        runs.finish.assert_awaited_once()
