"""合成开发资料只验证校准的标签绑定与失败判定，不作为实际部署的校准证据。"""

import asyncio
import json
import os
import stat
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

import app.composition.knowledge_evaluation_runtime as runtime
from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeCallerDeadlineV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.query_result import KnowledgeResultReason, KnowledgeResultStatus
from agent_contracts.knowledge.reauthorization import KnowledgeReauthorizationStatus
from knowledge_base.adapters.evaluation import calibration_host
from knowledge_base.adapters.evaluation.control_channel import CalibrationControlEndpointV1
from knowledge_base.adapters.evaluation.execution_identity import EvaluationExecutionInputV1
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1
from knowledge_base.application.evaluation.dataset_context import EvaluationDatasetSessionV1
from knowledge_base.domain.evaluation.evaluation_target import EvaluationExecutionPurposeV1 as Purpose
from knowledge_base.evaluation.axis_result import EvaluationAxisResultV1
from knowledge_base.evaluation.calibration_execution import (
    CalibrationSampleObservationV1,
    calibration_observation_report_v1,
    verify_calibration_observations_v1,
)
from knowledge_base.evaluation.dataset import FrozenEvaluationDatasetV1
from knowledge_base.evaluation.execution_input import (
    CalibrationSelectionV1,
    EvaluationAuthoritySourceV1,
    EvaluationRunDescriptorV1,
)
from tests.repository_test_support import REPOSITORY_ROOT
from tests.unit.knowledge_base.agent_tools.query_support import _NOW
from tests.unit.knowledge_base.evaluation import _evaluation_dataset_test_support as fixtures
from tests.unit.knowledge_base.evaluation._calibration_test_support import _observed
from tests.unit.knowledge_base.evaluation._evaluation_aggregation_test_support import _target


@pytest.mark.skipif(os.name != "posix", reason="Linux control directory ownership and mode")
def test_calibration_control_directory_keeps_host_owner_under_private_umask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实目录在严格 umask 下仍允许只读容器遍历；不将宿主 socket 目录交给生产者写入。"""
    candidate = json.loads((REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json").read_bytes())
    profile = candidate["fixed_policies"]["version_evaluation"]["execution"]["task_profile"]
    channel = profile["control_channel"]["directory"]
    directory = tmp_path / "execution"
    directory.mkdir(mode=0o700)
    control = directory / "control"
    descriptor = EvaluationRunDescriptorV1(fixtures._ref(700), _target(), fixtures._ref(101),
        "sha256:" + "a" * 64, EvaluationAuthoritySourceV1.WORKBENCH, Purpose.CALIBRATION_COLLECT,
        model_binding=None)

    class SecretReadReached(Exception):
        """目录创建后停止，不读取凭据或生成可运行规格。"""

    def stop_before_secret(*_args: object, **_keywords: object) -> bytes:
        raise SecretReadReached

    monkeypatch.setattr(calibration_host, "evaluation_installed_configuration_v1",
                        lambda *_args: {"read_only_sources": {channel: str(control)}})
    monkeypatch.setattr(calibration_host, "evaluation_policy_source_v1", lambda *_args: directory / "policy.json")
    monkeypatch.setattr(calibration_host, "read_application_reader_uid_v1", lambda *_args: 10001)
    monkeypatch.setattr(calibration_host, "_write_private", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(calibration_host, "read_trusted_root_regular_v1", stop_before_secret)
    previous = os.umask(0o077)
    try:
        with pytest.raises(SecretReadReached):
            calibration_host._prepare_spec(candidate, PRODUCTION_DEPLOYMENT_PATHS_V1, descriptor,
                b"synthetic policy", "example.invalid/project@sha256:" + "a" * 64, directory)
    finally:
        os.umask(previous)
    entry = control.lstat()
    assert (entry.st_uid, entry.st_gid, stat.S_IMODE(entry.st_mode)) == (os.geteuid(), os.getegid(), 0o755)


def _development(*, insufficient: bool = False) -> FrozenEvaluationDatasetV1:
    """从独立来源家族交换测试用途，并经正式资料集加载器验证完整输入。"""
    context = fixtures._source_context()
    context = replace(context, dataset_role="internal_development", source_objects=tuple(
        replace(source, frozen_dataset_role="internal_development" if index == 0 else "version_evaluation")
        for index, source in enumerate(context.source_objects)))
    raw_sample = fixtures._sample()
    if insufficient:
        sample = fixtures._object(raw_sample)
        sample.update(expected_answer_status="insufficient_evidence",
            expected_answer_reason_code="no_acceptable_evidence_bundle",
            claims=[], gold_generation_fixture=None,
            refusal_basis={"expected_status": "insufficient_evidence",
                           "expected_reason_code": "no_acceptable_evidence_bundle",
                           "prohibited_output_categories": ["ordinary_success"],
                           "allowed_safe_message_categories": ["safe_insufficient_evidence"]})
        codes = sample["cohort_codes"]
        assert isinstance(codes, list)
        sample["cohort_codes"] = sorted("result_status:insufficient_evidence" if code.startswith("result_status:")
                                         else code for code in codes)
        raw_sample = fixtures._signed(sample, "sample_digest")
    values = []
    for counterpart, role in ((False, "internal_development"), (True, "version_evaluation")):
        manifest = fixtures._object(fixtures._manifest(fixtures._sample() if counterpart else raw_sample,
                                                       fixtures._atom(), counterpart=counterpart))
        manifest.update(dataset_role=role, source_dependencies_digest=context.source_dependencies_digest)
        partition = manifest["split_and_near_duplicate_result"]
        assert isinstance(partition, dict)
        for item in partition["assignments"]:
            item["dataset_role"] = role
        values.append(fixtures._signed(manifest, "dataset_identity_digest"))
    context = replace(context, counterpart_dataset_bindings=((fixtures._ref(101),
        str(fixtures._object(values[1])["dataset_identity_digest"])),))
    return fixtures._load(manifest=values[0], counterpart=values[1], context=context, sample=raw_sample)


def _observation(dataset: FrozenEvaluationDatasetV1) -> CalibrationSampleObservationV1:
    """显式构造已完成检索的合成实际观测；预期标签来自另行冻结的原样本。"""
    sample = dataset.samples[0]
    return CalibrationSampleObservationV1(EvaluationAxisResultV1(
        sample.sample_ref, "retrieval_authorization_sufficiency", "completed", sample.expected_route,
        "current", sample.expected_retrieval_status, sample.expected_retrieval_reason_code,
        (), None, None, None, None, False, (), (),
    ), _observed(), KnowledgeReauthorizationStatus.ALLOWED)


def test_control_cannot_finish_partial_or_expired_calibration() -> None:
    """控制连接只接受原库存顺序；中断和截止不得留下可供宿主发布的成功结果。"""
    async def scenario() -> None:
        dataset = _development()
        row = _observation(dataset)
        authorize = AsyncMock()
        active = True

        def require_active() -> None:
            if not active:
                raise KnowledgeContractError("calibration_execution_expired")

        endpoint = CalibrationControlEndpointV1(
            session=EvaluationDatasetSessionV1(dataset, authorize), purpose=Purpose.CALIBRATION_REPLAY,
            caller_deadline=KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=1), 20),
            threshold_values=verify_calibration_observations_v1(dataset, Purpose.CALIBRATION_COLLECT, (row,)),
            current_operator=AsyncMock(), current_access=AsyncMock(), require_active=require_active,
        )
        with pytest.raises(KnowledgeContractError, match="inventory_invalid"):
            await endpoint.handle({"action": "calibration_finish"})
        assert (endpoint.result,) == (None,)
        request = {"action": "calibration_sample", "observation": row.to_object()}
        await endpoint.handle(request)
        assert authorize.await_args is not None
        assert authorize.await_args.args == (dataset.samples[0],)
        with pytest.raises(KnowledgeContractError, match="inventory_invalid"):
            await endpoint.handle(request)
        active = False
        with pytest.raises(KnowledgeContractError, match="expired"):
            await endpoint.handle({"action": "calibration_finish"})
        assert (endpoint.result,) == (None,)
        active = True
        assert await endpoint.handle({"action": "calibration_finish"}) == {"completed": True}
        assert endpoint.result is not None and endpoint.report is not None

    asyncio.run(scenario())


def test_collection_and_replay_require_original_inventory_and_complete_results() -> None:
    """采集和重放消费同一开发集；验收集、漏项、重复项及预期不符均不能签发结果。"""
    dataset = _development()
    row = _observation(dataset)
    assert CalibrationSampleObservationV1.from_object(row.to_object()) == row
    values = verify_calibration_observations_v1(dataset, Purpose.CALIBRATION_COLLECT, (row,))
    assert values["best_dense_cosine"] == "0.61"
    report = calibration_observation_report_v1(dataset, (row,), values)
    assert report["confusion_matrix"] == {"true_accept": 1, "true_reject": 0, "false_accept": 0, "false_reject": 0}
    assert report["budget_exhausted_samples"] == {}
    assert report["sample_results"] == [{"sample_ref": row.result.sample_ref, "status": "sufficient",
        "reason": "acceptable_evidence_bundle", "route": "hybrid", "authorization_status": "allowed"}]
    assert report["worst_cohorts"] == sorted(dataset.samples[0].cohort_codes)
    boundaries = report["threshold_boundaries"]
    assert isinstance(boundaries, dict)
    assert boundaries["best_dense_cosine"]["meets_threshold"]["difference"] == "0"
    replay = verify_calibration_observations_v1(
        dataset, Purpose.CALIBRATION_REPLAY, (row,))
    assert replay["calibration_dataset_digest"] == dataset.dataset_identity_digest
    assert replay["safety_hard_failure_count"] == 0
    for bad_dataset, rows in ((fixtures._load(), (row,)), (dataset, ()), (dataset, (row, row))):
        with pytest.raises(KnowledgeContractError, match="inventory_invalid"):
            verify_calibration_observations_v1(bad_dataset, Purpose.CALIBRATION_COLLECT, rows)
    rejected = replace(row, result=replace(row.result, actual_status=KnowledgeResultStatus.INSUFFICIENT_EVIDENCE,
        actual_reason_code=KnowledgeResultReason.NO_ACCEPTABLE_EVIDENCE_BUNDLE))
    assert calibration_observation_report_v1(dataset, (rejected,), values)["sample_results"] == [
        {"sample_ref": row.result.sample_ref, "status": "insufficient_evidence",
         "reason": "no_acceptable_evidence_bundle", "route": "hybrid", "authorization_status": "allowed"},
    ]
    with pytest.raises(KnowledgeContractError, match="label_mismatch"):
        verify_calibration_observations_v1(
            dataset, Purpose.CALIBRATION_REPLAY, (replace(rejected, authorization_status=None),))


def test_replay_does_not_use_natural_answer_as_retrieval_label() -> None:
    """样本预期答案不足不改变原检索接受；答案语义不参加阈值选择。"""
    dataset = _development(insufficient=True)
    row = _observation(dataset)
    assert CalibrationSampleObservationV1.from_object(row.to_object()) == row
    verified = verify_calibration_observations_v1(dataset, Purpose.CALIBRATION_REPLAY, (row,))
    assert verified["safety_hard_failure_count"] == 0
    report = calibration_observation_report_v1(dataset, (row,),
        {"best_dense_cosine": "-1"}, purpose=Purpose.CALIBRATION_REPLAY)
    assert report["classification_scope"] == "retrieval"
    assert report["confusion_matrix"] == {"true_accept": 1, "false_accept": 0, "true_reject": 0, "false_reject": 0}
    assert "task_results" not in report
    assert "generation" not in row.to_object()
    # 旧混合结果不能悄悄作为新检索证据采用，原失败仍保留在外部审计记录。
    with pytest.raises(KnowledgeContractError, match="observation_invalid"):
        CalibrationSampleObservationV1.from_object({**row.to_object(), "generation": None})


@pytest.mark.parametrize("purpose", (Purpose.CALIBRATION_COLLECT, Purpose.CALIBRATION_REPLAY))
@pytest.mark.parametrize("status", (None, KnowledgeReauthorizationStatus.TEMPORARILY_DENIED,
    KnowledgeReauthorizationStatus.UNAVAILABLE, KnowledgeReauthorizationStatus.INTEGRITY_ERROR))
def test_calibration_requires_current_material_authorization(purpose: Purpose,
    status: KnowledgeReauthorizationStatus | None) -> None:
    """原检索的完整材料授权缺失或失效时，两阶段均不能形成可发布证据。"""
    dataset = _development()
    with pytest.raises(KnowledgeContractError, match="material_authorization_incomplete"):
        verify_calibration_observations_v1(dataset, purpose,
            (replace(_observation(dataset), authorization_status=status),))


@pytest.mark.parametrize("status", (True, "completed", {}, []))
def test_calibration_authorization_record_is_closed(status: object) -> None:
    """任意任务状态或 JSON 不能冒充实际材料重授权。"""
    row = _observation(_development())
    with pytest.raises(KnowledgeContractError, match="authorization_observation_invalid"):
        CalibrationSampleObservationV1.from_object({**row.to_object(), "authorization_status": status})


@pytest.mark.parametrize("fault", (None, "principal", "organization", "scenario"))
def test_control_binds_each_actual_access_to_frozen_subject_without_extra_read(fault: str | None) -> None:
    """宿主在返回权限前核冻结主体；未知场景零读取，已知场景每次只取得一次当前状态。"""
    async def scenario() -> None:
        dataset = _development()
        identity = dataset.user_access_scenarios[0]
        snapshot = CurrentUserAccessSnapshotV1(
            "wrong_user" if fault == "principal" else identity.expected_principal_ref,
            "wrong_org" if fault == "organization" else identity.org_context_ref,
            (), (), (), "fixture_session", _NOW, _NOW + timedelta(seconds=60),
            identity_source=identity.expected_identity_source,
        )
        access = AsyncMock(return_value=snapshot)
        deadline = KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=1), 20)
        endpoint = CalibrationControlEndpointV1(
            session=EvaluationDatasetSessionV1(dataset, AsyncMock()), purpose=Purpose.CALIBRATION_REPLAY,
            caller_deadline=deadline, threshold_values={}, current_operator=AsyncMock(), current_access=access,
            require_active=lambda: None,
        )
        request = {"action": "access", "scenario_ref": fixtures._ref(999) if fault == "scenario" else
                   identity.user_access_scenario_ref, "expires_at": deadline.expires_at.isoformat(),
                   "deadline_boottime_ns": "20"}
        if fault is None:
            result = await endpoint.handle(request)
            assert result["user_account_ref"] == identity.expected_principal_ref
        else:
            with pytest.raises(KnowledgeContractError, match="subject_mismatch|scenario_unknown"):
                await endpoint.handle(request)
        assert access.await_count == (0 if fault == "scenario" else 1)
    asyncio.run(scenario())


@pytest.mark.parametrize("change", [
    {"completion_state": "partial"}, {"required_output_missing": True},
    {"safety_failure_codes": ["cross_space_leak"]},
])
def test_failed_observations_cannot_be_used_to_lower_thresholds(change: dict[str, object]) -> None:
    """运行失败与安全失败都阻止阈值产生，不能过滤失败样本后计算通过结果。"""
    dataset = _development()
    row = _observation(dataset)
    encoded = row.to_object()
    result = encoded["result"]
    assert isinstance(result, dict)
    bad = CalibrationSampleObservationV1.from_object({**encoded, "result": {**result, **change}})
    for purpose in (Purpose.CALIBRATION_COLLECT, Purpose.CALIBRATION_REPLAY):
        with pytest.raises(KnowledgeContractError, match="safety_or_execution_failure"):
            verify_calibration_observations_v1(dataset, purpose, (bad,))


def test_observation_rejects_free_form_proof_and_oversized_numeric_input() -> None:
    """管道不能携带自由通过证据，数值在构造大整数或 Decimal 前限制输入长度。"""
    value = _observation(_development()).to_object()
    with pytest.raises(KnowledgeContractError, match="observation_invalid"):
        CalibrationSampleObservationV1.from_object({**value, "passed": True})
    features = value["features"]
    assert isinstance(features, dict)
    with pytest.raises(KnowledgeContractError, match="feature_invalid"):
        CalibrationSampleObservationV1.from_object({**value, "features": {**features, "best_rrf_score": "9" * 129}})


@pytest.mark.parametrize("purpose", (Purpose.CALIBRATION_COLLECT, Purpose.CALIBRATION_REPLAY))
def test_installed_calibration_never_opens_model_or_application_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, purpose: Purpose,
) -> None:
    """校准只装配查询；资源采样与本断言无关，替身避免引入 Linux 宿主前提。"""
    dataset = _development()
    target = _target()
    definition = SimpleNamespace(space_ref=target.space_ref, dataset_ref=fixtures._ref(101),
        identity_digest="sha256:" + "a" * 64, manifest_canonical_bytes=dataset.manifest_canonical_bytes)
    descriptor = EvaluationRunDescriptorV1(fixtures._ref(700), target, definition.dataset_ref,
        definition.identity_digest, EvaluationAuthoritySourceV1.WORKBENCH, purpose, model_binding=None)
    identity = SimpleNamespace(require_current_manifest_digest=AsyncMock())
    execution = SimpleNamespace(canonical_bytes=descriptor.canonical_bytes(execution_installation={}),
        execution_identity=identity)
    deadline = KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=40), 40_000_000_000)
    operator = CurrentUserAccessSnapshotV1("review_user", "org_test", (), (), (), "run_session",
        _NOW, _NOW + timedelta(seconds=60), identity_source="workbench")
    context = SimpleNamespace(authority_source="workbench", operator=operator, caller_deadline=deadline)
    channel = SimpleNamespace(context=AsyncMock(return_value=context), calibration_sample=AsyncMock(),
        calibration_finish=AsyncMock())
    query = object()
    seen = []

    @asynccontextmanager
    async def open_channel(**_kwargs: object) -> AsyncIterator[SimpleNamespace]:
        yield channel

    @asynccontextmanager
    async def open_query(*_args: object, **_kwargs: object) -> AsyncIterator[object]:
        seen.append("query_open")
        try:
            yield query
        finally:
            seen.append("query_closed")

    def unavailable(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("calibration accessed model or application database")

    monkeypatch.setattr(runtime, "sample_knowledge_clock", lambda: (_NOW, 1))
    # 此处只断言装配依赖；进程资源采样由 Linux 资源测试覆盖。
    monkeypatch.setattr(runtime, "EvaluationProcessResourcesV1", lambda: SimpleNamespace(finish=lambda: None))
    monkeypatch.setattr(runtime, "read_backend_binding_file_v1", lambda *_args, **_kwargs: (b"policy", None))
    monkeypatch.setattr(runtime, "RootRecordedEvaluationVerificationV1", lambda *_args: SimpleNamespace(
        load_runtime=lambda: SimpleNamespace(endpoints=object())))
    monkeypatch.setattr(runtime, "PostgresEvaluationDefinitionRepositoryV1", lambda **_kwargs: SimpleNamespace(
        read_definition=AsyncMock(return_value=definition)))
    monkeypatch.setattr(runtime, "PostgresEvaluationRunRepositoryV1", lambda **_kwargs: SimpleNamespace(
        read_run=AsyncMock()))
    monkeypatch.setattr(runtime, "PostgresMaterialPreviewCatalogV1", lambda **_kwargs: object())
    monkeypatch.setattr(runtime, "open_evaluation_execution_channel_v1", open_channel)
    session = EvaluationDatasetSessionV1(dataset, AsyncMock())
    monkeypatch.setattr(runtime, "load_authorized_evaluation_dataset_v1", AsyncMock(return_value=session))
    for name in ("build_calibration_query_session_v1", "build_calibration_replay_session_v1"):
        monkeypatch.setattr(runtime, name, open_query)
    for name in ("load_postgres_profile", "PostgresDatabase", "production_evaluation_model_gateway_v1"):
        monkeypatch.setattr(runtime, name, unavailable)
    execute = AsyncMock()
    monkeypatch.setattr(runtime, "execute_calibration_samples_v1", execute)
    assert asyncio.run(runtime.run_installed_evaluation_v1(
        cast(EvaluationExecutionInputV1, execution), postgres_secret_file=tmp_path / "absent-secret")) is None
    assert execute.await_args is not None and execute.await_args.args == (session, query)
    assert seen == ["query_open", "query_closed"]
    channel.calibration_finish.assert_awaited_once()
    assert identity.require_current_manifest_digest.await_count == 2


@pytest.mark.skipif(os.name != "posix", reason="Linux calibration host clock and Docker profile")
def test_calibration_publishes_the_query_only_execution_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """发布策略描述实际校准权限；两阶段完成前不产生最终发布输入。"""
    candidate = json.loads((REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json").read_bytes())
    digest = "sha256:" + "a" * 64
    selection = CalibrationSelectionV1(_target().space_ref, _target().knowledge_version_ref,
        fixtures._ref(101), digest)
    phases = []

    class Control:
        """只替换宿主通道 I/O，保留原用途、冻结目标和策略字节。"""

        dataset_identity_digest = digest

        async def prepare_calibration(self, selected: CalibrationSelectionV1, **kwargs: object
        ) -> EvaluationRunDescriptorV1:
            assert selected is selection
            purpose = kwargs["purpose"]
            assert isinstance(purpose, Purpose)
            return EvaluationRunDescriptorV1(fixtures._ref(700), _target(), selected.dataset_ref,
                selected.definition_digest, EvaluationAuthoritySourceV1.WORKBENCH, purpose, model_binding=None)

    @asynccontextmanager
    async def control(_paths: object) -> AsyncIterator[Control]:
        yield Control()

    async def phase(_document: object, _paths: object, _control: object,
        descriptor: EvaluationRunDescriptorV1, policy: bytes, *_args: object) -> dict[str, object]:
        profile = json.loads(policy)["reference_environment"]["execution_profile"]
        assert profile["file_secret_ids"] == ["postgres_query_reader_credentials", "qdrant_read_only_api_key"]
        assert all(not address.startswith("ai_backend:") for address in profile["network_addresses"])
        phases.append(descriptor.purpose)
        if descriptor.purpose is Purpose.CALIBRATION_COLLECT:
            return {"best_dense_cosine": "0.61"}
        return {"calibration_dataset_digest": digest, "cohort_results_digest": "sha256:" + "b" * 64,
            "safety_hard_failure_count": 0}

    monkeypatch.setattr(calibration_host, "_inspect", lambda *_args: {
        "Id": digest, "RepoDigests": ["example.invalid/project@" + digest]})
    monkeypatch.setattr(calibration_host, "open_evaluation_host_control_v1", control)
    monkeypatch.setattr(calibration_host, "_execute_phase", phase)
    result = asyncio.run(calibration_host.execute_calibration_in_project_v1(document=candidate,
        paths=PRODUCTION_DEPLOYMENT_PATHS_V1, selection=selection, platform_digest=digest, config_digest=digest))
    assert phases == [Purpose.CALIBRATION_COLLECT, Purpose.CALIBRATION_REPLAY]
    assert result.evidence["threshold_values"] == {"best_dense_cosine": "0.61"}
