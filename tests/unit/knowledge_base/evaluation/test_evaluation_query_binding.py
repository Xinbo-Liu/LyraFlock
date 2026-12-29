"""候选身份、完整策略及首次校准边界；内存记录不代表实际评测或环境已通过。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_BINDING_PROBE_PATH,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
)
from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.adapters.filesystem import evaluation_verification
from knowledge_base.adapters.filesystem.backend_binding_files import (
    _backend_acl_bytes_v1,
    require_backend_binding_acl_v1,
    set_backend_record_acl_v1,
)
from knowledge_base.adapters.filesystem.evaluation_verification import (
    RootRecordedCalibrationReplayVerificationV1,
    RootRecordedCalibrationVerificationV1,
)
from knowledge_base.adapters.filesystem.query_verification import _pointer, verify_backend_binding_record_v1
from knowledge_base.adapters.governance.binding_probe import _build_validation_record_v1, _ResolvedProcedureV1
from knowledge_base.adapters.postgres.evaluation_query import PostgresEvaluationQueryCatalogV1
from knowledge_base.domain.evaluation.evaluation_policy import (
    read_evaluation_policy_object_v1,
    require_evaluation_sufficiency_v1,
)
from knowledge_base.domain.evaluation.evaluation_target import EvaluationTargetBindingV1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.governance.binding_identity import binding_runner_identity_v1
from knowledge_base.domain.query.models import QuerySufficiencyThresholdsV1
from tests.repository_test_support import REPOSITORY_ROOT
from tests.unit.knowledge_base.evaluation._evaluation_query_binding_test_support import _seal, _target

_BOUNDS: dict[str, object] = {
    "best_dense_cosine": "-1",
}


@pytest.mark.parametrize("digest_matches", (True, False))
def test_host_calibration_accepts_candidate_decimals_but_still_requires_publication(
    monkeypatch: pytest.MonkeyPatch, digest_matches: bool,
) -> None:
    """真实候选配置不因合法小数失败；绑定摘要不符或后续发布来源缺失仍拒绝派发。"""
    from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1
    from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineResolverV1

    raw = (REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json").read_bytes()
    document = json.loads(raw)
    baseline = KnowledgeContractBaselineV1(document["document_version"],
        "sha256:" + hashlib.sha256(raw if digest_matches else b"different").hexdigest(), "sha256:" + "a" * 64)
    monkeypatch.setattr(KnowledgeContractBaselineResolverV1, "resolve", lambda _: baseline)
    reads: list[Path] = []

    def read(path: Path, **_keywords: object) -> bytes:
        reads.append(path)
        if path == Path(KNOWLEDGE_CANDIDATE_LOCK_PATH):
            return raw
        raise FileNotFoundError("unpublished calibration installation")

    monkeypatch.setattr(evaluation_verification, "read_trusted_root_regular_v1", read)
    if digest_matches:
        with pytest.raises(FileNotFoundError, match="unpublished calibration installation"):
            evaluation_verification.require_host_evaluation_calibration_v1(
                PRODUCTION_DEPLOYMENT_PATHS_V1, artifact_digest="sha256:" + "b" * 64)
        assert reads[-1] == Path(KNOWLEDGE_BINDING_PROBE_PATH)
    else:
        with pytest.raises(ValueError, match="candidate changed"):
            evaluation_verification.require_host_evaluation_calibration_v1(
                PRODUCTION_DEPLOYMENT_PATHS_V1, artifact_digest="sha256:" + "b" * 64)
        assert reads == [Path(KNOWLEDGE_CANDIDATE_LOCK_PATH)]


@pytest.mark.parametrize("case", (
    "current", "stale", "bad_policy", "denied", "image_mismatch", "binding_mismatch",
    "stale_policy_changed", "stale_probe_changed",
))
def test_host_calibration_distinguishes_previous_artifact_from_invalid_current_inputs(
    monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    """实际策略解析区分旧制品；当前镜像、权限、规范及同制品绑定错误不能被当作待校准。"""
    from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1
    from knowledge_base.adapters.filesystem.backend_binding_files import BindingProbeArtifactIdentityV1
    from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineResolverV1
    from knowledge_base.evaluation.policy import build_evaluation_policy_v1

    raw = (REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json").read_bytes()
    document = json.loads(raw)
    current_artifact = "sha256:" + "a" * 64
    policy = build_evaluation_policy_v1(
        candidate_sufficiency=document["fixed_policies"]["sufficiency"], threshold_values=_BOUNDS,
        evaluator_artifact_digest="sha256:" + "b" * 64 if case.startswith("stale") else current_artifact,
        reference_environment={"test": "fixture"},
    )
    baseline = KnowledgeContractBaselineV1(document["document_version"],
        "sha256:" + hashlib.sha256(raw).hexdigest(), "sha256:" + "c" * 64)
    monkeypatch.setattr(KnowledgeContractBaselineResolverV1, "resolve", lambda _: baseline)
    monkeypatch.setattr(evaluation_verification, "probe_binding_artifact_identity_v1",
                        lambda _probe: BindingProbeArtifactIdentityV1("d" * 40, None, None))
    verified: list[str] = []
    reads: dict[Path, int] = {}

    def read(path: Path, **_keywords: object) -> bytes:
        reads[path] = reads.get(path, 0) + 1
        if path == Path(KNOWLEDGE_CANDIDATE_LOCK_PATH):
            return raw
        if path == evaluation_verification._EVALUATION_POLICY_PATH:
            if case == "denied":
                raise PermissionError("policy access denied")
            if case == "bad_policy":
                return policy.replace(b'"kb.evaluation-policy/1"', b'"kb.evaluation-policy/2"')
            if case == "stale_policy_changed" and reads[path] > 1:
                return policy + b" "
            return policy
        if case == "stale_probe_changed" and path == Path(KNOWLEDGE_BINDING_PROBE_PATH) and reads[path] > 1:
            return b"changed provider"
        return b"synthetic external installation input"

    def verify(_document: object, _baseline: object, binding: str, _payload: bytes,
               **_keywords: object) -> dict[str, object]:
        verified.append(binding)
        if binding == "knowledge-project-service-image-digest":
            return {"final_linux_amd64_manifest_digest":
                    "sha256:" + "f" * 64 if case == "image_mismatch" else current_artifact}
        if case == "binding_mismatch":
            raise ValueError("query verification runner mismatch")
        return {"threshold_values": _BOUNDS}

    monkeypatch.setattr(evaluation_verification, "read_trusted_root_regular_v1", read)
    monkeypatch.setattr(evaluation_verification, "verify_backend_binding_record_v1", verify)
    if case in {"bad_policy", "denied", "image_mismatch", "binding_mismatch",
                "stale_policy_changed", "stale_probe_changed"}:
        with pytest.raises(PermissionError if case == "denied" else ValueError):
            evaluation_verification.host_evaluation_calibration_is_current_v1(
                PRODUCTION_DEPLOYMENT_PATHS_V1, artifact_digest=current_artifact)
    else:
        assert evaluation_verification.host_evaluation_calibration_is_current_v1(
            PRODUCTION_DEPLOYMENT_PATHS_V1, artifact_digest=current_artifact) is (case == "current")
        assert verified == (["knowledge-project-service-image-digest", "first-release-sufficiency-thresholds"]
                            if case == "current" else ["knowledge-project-service-image-digest"])
        if case == "stale":
            with pytest.raises(ValueError, match="calibration evaluator changed"):
                evaluation_verification.require_host_evaluation_calibration_v1(
                    PRODUCTION_DEPLOYMENT_PATHS_V1, artifact_digest=current_artifact)


def test_repeated_queries_reuse_installation_but_changed_calibration_invalidates_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实文件同长度变化和恢复不能复活缓存；并发查询不重复执行完整安装核验。"""
    policy_path, record_root = tmp_path / "policy.json", tmp_path / "records"
    record_root.mkdir()
    policy_path.write_bytes(b"initial")
    for name in ("knowledge-project-service-image-digest", "first-release-sufficiency-thresholds"):
        (record_root / (name + ".json")).write_bytes(b"initial")
    monkeypatch.setattr(evaluation_verification, "_EVALUATION_POLICY_PATH", policy_path)
    monkeypatch.setattr(evaluation_verification, "_BINDING_RECORD_ROOT", record_root)
    monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
    monkeypatch.setattr(time, "clock_gettime_ns", lambda _clock: 1, raising=False)
    target = _target()

    class Execution:
        async def require_current_manifest_digest(self) -> str:
            return target.implementation_artifact_digest

    verification = evaluation_verification.RootRecordedEvaluationVerificationV1(target, _policy({}), Execution())
    complete_checks: list[int] = []

    def validate(deadline: int) -> QuerySufficiencyThresholdsV1:
        complete_checks.append(deadline)
        return QuerySufficiencyThresholdsV1.from_verified_evidence(_BOUNDS)

    monkeypatch.setattr(verification, "_verify_original", validate)
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "org_demo", use_context="general_assistance")

    async def scenario() -> None:
        results = await asyncio.gather(*(verification.verify(scope, deadline_boottime_ns=100) for _ in range(4)))
        assert all(item == results[0] for item in results) and complete_checks == [100]
        # 无关记录出现不能使本次完整输入失效。
        (record_root / "unrelated.json").write_bytes(b"other")
        await verification.verify(scope, deadline_boottime_ns=100)
        assert complete_checks == [100]
        original = record_root / "first-release-sufficiency-thresholds.json"
        original.write_bytes(b"changed")
        with pytest.raises(ValueError, match="inputs changed"):
            await verification.verify(scope, deadline_boottime_ns=100)
        original.write_bytes(b"initial")
        with pytest.raises(ValueError, match="session invalidated"):
            await verification.verify(scope, deadline_boottime_ns=100)
        assert complete_checks == [100]

    asyncio.run(scenario())






def _policy(sufficiency: object) -> bytes:
    """只为身份边界组装完整字段，指标域由父评测器的完整 Policy 类型验证。

    参数:
        sufficiency（object）表示候选原充分性规则。

    返回:
        bytes: 完整策略摘要覆盖的测试原字节。
    """
    return _seal({
        "schema_version": "kb.evaluation-policy/1", "axis_codes": [], "sample_contract_code": "KB-EVAL-002",
        "metric_definitions": {}, "hard_thresholds": {}, "quality_thresholds": {}, "required_cohorts": {},
        "decision_scopes": {},
        "sufficiency": {"policy": sufficiency, "threshold_values": _BOUNDS}, "statistical_rules": {},
        "evaluator_artifact_digest": "sha256:" + "e" * 64, "randomness_settings": {}, "reference_environment": {},
    }, "evaluation_policy_digest")


def test_target_rejects_resigned_noncanonical_revision_and_changed_bound_identity() -> None:
    """完整 uint64 不损失精度；重新自签不能放行布尔数、前导零或额外选版本字段。"""
    original = _target()
    assert original.built_access_revision == (1 << 64) - 1
    value = json.loads(original.canonical_bytes())
    value.pop("evaluation_target_identity_digest")
    for changes in ({"built_access_revision": True}, {"built_access_revision": "01"}, {"active_version": True}):
        with pytest.raises(KnowledgeContractError):
            EvaluationTargetBindingV1.from_canonical_bytes(
                _seal({**value, **changes}, "evaluation_target_identity_digest"),
            )
    tampered = json.loads(original.canonical_bytes())
    tampered["implementation_artifact_digest"] = "sha256:" + "b" * 64
    with pytest.raises(KnowledgeContractError):
        EvaluationTargetBindingV1.from_canonical_bytes(canonical_json_bytes_v1(tampered))


def test_candidate_stays_bound_across_unrelated_access_changes() -> None:
    """评测可以跨无关访问修订继续，但候选采用身份改变后不能恢复旧值继续。"""
    identity = json.loads(_target().canonical_bytes())
    identity.pop("evaluation_target_identity_digest")
    identity["built_access_revision"] = "1"
    target = EvaluationTargetBindingV1.from_canonical_bytes(_seal(identity, "evaluation_target_identity_digest"))
    catalog = PostgresEvaluationQueryCatalogV1(target, endpoints=KnowledgeServiceEndpointsV1(
        KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION,
    ))
    context: dict[str, object] = {
        "space_ref": target.space_ref, "knowledge_version_ref": target.knowledge_version_ref,
        "state_revision": 1, "access_revision": 1, "accepted_attempt_ref": "original_attempt",
        "collection_ref": "original_collection", "retrieval_manifest_ref": "original_manifest",
        "build_operation_ref": "original_operation", "writer_revoke_outbox_ref": "original_revoke",
        "writer_revoke_result_digest": "sha256:" + "1" * 64,
        "index_finalization_record_digest": "sha256:" + "2" * 64,
        "freshness_snapshot_ref": "original_freshness", "freshness_snapshot_digest": "sha256:" + "3" * 64,
        "observed_at": "2026-09-13T00:00:00Z",
    }
    catalog._require_state(context)
    catalog._require_state({**context, "access_revision": 2, "observed_at": "2026-09-13T00:00:01Z"})
    catalog.require_valid()
    with pytest.raises(ValueError, match="state changed"):
        catalog._require_state({**context, "state_revision": 2})
    with pytest.raises(ValueError, match="unavailable or changed"):
        catalog.require_valid()


def test_calibration_record_uses_full_policy_digest_and_rejects_old_local_projection() -> None:
    """既有记录编码与消费器共享完整策略语义；内存测试不声称校准 producer 已执行。"""
    raw = (Path(__file__).parents[4] / "docs/knowledge_base/contract/candidate-lock.json").read_bytes()
    document = json.loads(raw)
    policy = read_evaluation_policy_object_v1(_policy(document["fixed_policies"]["sufficiency"]))
    require_evaluation_sufficiency_v1(policy, candidate_sufficiency=document["fixed_policies"]["sufficiency"],
                                     threshold_values=_BOUNDS)
    baseline = KnowledgeContractBaselineV1(document["document_version"], "sha256:" + hashlib.sha256(raw).hexdigest(),
                                            "sha256:" + "c" * 64)
    binding_id = "first-release-sufficiency-thresholds"
    binding = document["derived_bindings"][binding_id]
    selected = _ResolvedProcedureV1(
        binding_id, f"bind:{binding_id}:v1", "calibrate_first_release_sufficiency_thresholds", "controlled_calibration",
        "sha256:" + hashlib.sha256(canonical_json_bytes_v1({"input_identity_refs": [
            {"identity_ref": ref, "value": _pointer(document, ref)} for ref in binding["input_identity_refs"]
        ]})).hexdigest(), tuple(sorted(binding["required_evidence_fields"])), binding,
    )
    image, probe = "sha256:" + "d" * 64, "sha256:" + "f" * 64
    for expected in (True, False):
        evidence: dict[str, object] = {
            "calibration_dataset_digest": "sha256:" + "1" * 64,
            "cohort_results_digest": "sha256:" + "2" * 64,
            "evaluation_policy_digest": policy["evaluation_policy_digest"] if expected else "sha256:" + hashlib.sha256(
                canonical_json_bytes_v1(document["fixed_policies"]["sufficiency"])).hexdigest(),
            "safety_hard_failure_count": 0, "threshold_values": _BOUNDS,
        }
        record = canonical_json_bytes_v1(_build_validation_record_v1(
            selected=selected, baseline=baseline, evidence=evidence,
            runner_artifact_digest=binding_runner_identity_v1(project_service_image_digest=image,
                                                              provider_entrypoint_sha256=probe),
            provider_entrypoint_sha256=probe, checked_at=datetime(2026, 1, 1, tzinfo=UTC),
        ))
        if expected:
            assert (
                verify_backend_binding_record_v1(
                    document,
                    baseline,
                    binding_id,
                    record,
                    source="a" * 40,
                    probe_digest=probe,
                    deployment=None,
                    prior={"knowledge-project-service-image-digest": {"final_linux_amd64_manifest_digest": image}},
                    evaluation_policy_digest=str(policy["evaluation_policy_digest"]),
                )
                == evidence
            )
        else:
            with pytest.raises(ValueError, match="policy mismatch"):
                verify_backend_binding_record_v1(
                    document,
                    baseline,
                    binding_id,
                    record,
                    source="a" * 40,
                    probe_digest=probe,
                    deployment=None,
                    prior={"knowledge-project-service-image-digest": {"final_linux_amd64_manifest_digest": image}},
                    evaluation_policy_digest=str(policy["evaluation_policy_digest"]),
                )


class _TestActualImage:
    """仅测试明确的无参数实际镜像能力；不从传入 target 求期望值。"""

    digest = "sha256:" + "a" * 64

    async def require_current_manifest_digest(self) -> str:
        """返回固定测试运行镜像。

        返回:
            str: 测试能力的实际观测替身，不是环境通过记录。
        """
        return self.digest


def test_first_calibration_only_uses_fixed_bounds_and_never_claims_threshold_record() -> None:
    """独立开发验证器无校准记录分支；输入必须是冻结宽域，而不是任意现场阈值。"""
    verifier = RootRecordedCalibrationVerificationV1(_target(), _policy({}), _TestActualImage())
    assert verifier._record_ids() == ("knowledge-project-service-image-digest",)
    assert verifier._threshold_values({"knowledge-project-service-image-digest": {}}) == _BOUNDS
    with pytest.raises(ValueError, match="image evidence missing"):
        verifier._threshold_values({})
    policy = json.loads(_policy({}))
    policy.pop("evaluation_policy_digest")
    policy["sufficiency"]["threshold_values"]["best_dense_cosine"] = "0.5"
    altered = RootRecordedCalibrationVerificationV1(
        _target(), _seal(policy, "evaluation_policy_digest"), _TestActualImage(),
    )
    with pytest.raises(ValueError, match="fixed domain bounds"):
        altered._threshold_values({"knowledge-project-service-image-digest": {}})
    replay = RootRecordedCalibrationReplayVerificationV1(
        _target(), _seal(policy, "evaluation_policy_digest"), _TestActualImage(),
    )
    assert replay._record_ids() == ("knowledge-project-service-image-digest",)
    assert replay._threshold_values({"knowledge-project-service-image-digest": {}})["best_dense_cosine"] == "0.5"


def test_actual_image_drift_permanently_invalidates_candidate_session() -> None:
    """实际执行能力变化后不能恢复旧值继续原运行，目标摘要不充当镜像证明。"""
    actual = _TestActualImage()
    verifier = RootRecordedCalibrationVerificationV1(_target(), _policy({}), actual)
    asyncio.run(verifier.require_execution_identity())
    actual.digest = "sha256:" + "b" * 64
    with pytest.raises(ValueError, match="actual image"):
        asyncio.run(verifier.require_execution_identity())
    actual.digest = "sha256:" + "a" * 64
    with pytest.raises(ValueError, match="invalidated"):
        asyncio.run(verifier.require_execution_identity())


@pytest.mark.skipif(sys.platform != "linux", reason="真实 POSIX ACL 与 UID 切换只在 Linux 验证")
@pytest.mark.parametrize("application_uid", (10001, 10031))
@pytest.mark.parametrize("reader", ("application", "evaluation", "other"))
@pytest.mark.requires_root
def test_original_record_acl_only_allows_two_named_readers(application_uid: int, reader: str) -> None:
    """用实际子进程 UID 证明两名读者只读、其它用户拒绝，不改变现存部署记录。

    参数:
        application_uid（int）表示本次夹具明确选择的应用读者，不读取现存部署配置。
        reader（str）表示应用、评测或不在闭集中的实际测试进程。
    """
    if os.geteuid() != 0:
        pytest.skip("真实 UID 子进程需要 root；不以模拟 chmod 代替")
    uid = {"application": application_uid, "evaluation": 10030, "other": 10002}[reader]
    with tempfile.TemporaryDirectory(prefix="lyraflock-kb-e8-acl-") as directory:
        parent = Path(directory)
        parent.chmod(0o710)
        os.setxattr(parent, "system.posix_acl_access", _backend_acl_bytes_v1(0o710, 1, application_uid=application_uid))
        path = parent / "record.json"
        path.write_bytes(b'{"test_only":true}')
        path.chmod(0o440)
        with path.open("rb") as handle:
            set_backend_record_acl_v1(handle.fileno(), application_uid=application_uid)
            require_backend_binding_acl_v1(handle.fileno(), access=4, application_uid=application_uid)
        child = (
            "import os,sys;os.setgroups([]);os.setgid(int(sys.argv[1]));os.setuid(int(sys.argv[1]));"
            "directory_fd=int(sys.argv[2])\n"
            "for flags in (os.O_RDONLY,os.O_WRONLY):\n"
            " try: fd=os.open('record.json',flags,dir_fd=directory_fd)\n"
            " except PermissionError: print('denied')\n"
            " else: os.close(fd);print('allowed')\n"
        )
        descriptor = os.open(parent, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            completed = subprocess.run([sys.executable, "-I", "-B", "-c", child, str(uid), str(descriptor)],
                                       pass_fds=(descriptor,), check=True, capture_output=True, text=True, timeout=5)
        finally:
            os.close(descriptor)
        assert completed.stdout.splitlines() == (["allowed", "denied"] if uid in {application_uid, 10030}
                                                else ["denied", "denied"])
        with path.open("rb") as handle:
            os.removexattr(handle.fileno(), "system.posix_acl_access")
            with pytest.raises(OSError):
                require_backend_binding_acl_v1(handle.fileno(), access=4, application_uid=application_uid)
